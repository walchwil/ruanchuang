param([string]$Serial = 'emulator-5554', [ValidateSet('question','classroom','pdf','pdf_dag','photo','recommendation','meeting')][string]$Workflow = 'question', [switch]$MeetingEarlyReinstall)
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
$env:PYTHONPYCACHEPREFIX = Join-Path $env:TEMP 'pycache'
$env:PYTHONWARNINGS = 'ignore'
$adb = Join-Path $env:ANDROID_HOME 'platform-tools/adb.exe'
$gradle = Join-Path $env:GRADLE_USER_HOME 'gradle-dist/gradle-9.1.0/bin/gradle.bat'
$python = Join-Path $workspace '.venv/Scripts/python.exe'
if ((& $adb -s $Serial get-state) -ne 'device' -or $LASTEXITCODE -ne 0) { throw 'Start the disposable emulator first' }
foreach ($port in 18000,18001) {
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { throw "Test port $port is occupied" }
}
$directory = Join-Path $env:TEMP ('native-' + $Workflow + '-' + [Guid]::NewGuid().ToString('N'))
$log = Join-Path $env:TEMP ('android-' + $Workflow + '-recovery.log')
$testMethod = switch ($Workflow) {
    'question' { 'com.example.help_stu_agent.QuestionRecoveryRuntimeTest#offlineQueueLinkedHistoryClearAndRealReinstall' }
    'classroom' { 'com.example.help_stu_agent.ClassroomAgentRuntimeTest#callbackUsesOwnedLongTermMemoryAndVisibleDailyRecap' }
    'pdf' { 'com.example.help_stu_agent.PdfRecoveryRuntimeTest#offlinePdfSurvivesProcessAndServerRestartAndReinstall' }
    'pdf_dag' { 'com.example.help_stu_agent.PdfRecoveryRuntimeTest#independentModulesPublishBeforeBriefAndRecoverWithoutPhone' }
    'photo' { 'com.example.help_stu_agent.PhotoRecoveryRuntimeTest#offlinePhotoSurvivesDeviceAndServerRestartAndReinstall' }
    'recommendation' { 'com.example.help_stu_agent.RecommendationRuntimeTest#renderedRecommendationFollowsAccountAndRejectsFailedOrLateResponses' }
    'meeting' { 'com.example.help_stu_agent.MeetingRecoveryRuntimeTest#realRecordingSurvivesDeviceAndServerRestartAndReinstall' }
}
$helpers = @()
$profileAttempted = $false
$probeSettings = @{}
foreach ($key in 'captive_portal_http_url','captive_portal_https_url','captive_portal_use_https') {
    $probeSettings[$key] = (& $adb -s $Serial shell settings get global $key).Trim()
    if ($LASTEXITCODE -ne 0) { throw "Cannot read emulator probe setting $key" }
}
$artifacts = @('app/build/outputs/apk/debug/app-debug.apk', 'app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk')
function Install-Artifacts {
    foreach ($artifact in $artifacts) {
        & $adb -s $Serial install -r $artifact
        if ($LASTEXITCODE -ne 0) { throw "Failed to install $artifact" }
    }
}
function Remove-Installation {
    foreach ($package in 'com.example.help_stu_agent.test','com.example.help_stu_agent') {
        $result = & $adb -s $Serial uninstall $package
        if ($LASTEXITCODE -ne 0 -or ($result -join "`n") -notmatch '(?m)^Success\r?$') { throw "Failed to uninstall $package" }
    }
}
function Set-Network([bool]$Connected) {
    $mode = if ($Connected) { 'disable' } else { 'enable' }
    & $adb -s $Serial shell cmd connectivity airplane-mode $mode
    if ($LASTEXITCODE -ne 0) { throw "Airplane-mode $mode failed" }
    $service = if ($Connected) { 'enable' } else { 'disable' }
    foreach ($kind in 'wifi','data') {
        & $adb -s $Serial shell svc $kind $service
        if ($LASTEXITCODE -ne 0) { throw "$kind $service failed" }
    }
    Start-Sleep -Seconds 2
}
function Invoke-Phase([string]$Phase) {
    Write-Output "$Workflow acceptance: $Phase"
    $result = & $adb -s $Serial shell am instrument -w -r -e class $testMethod `
        -e questionPhase $Phase -e pdfPhase $Phase -e photoPhase $Phase -e recommendationPhase $Phase -e meetingPhase $Phase com.example.help_stu_agent.test/androidx.test.runner.AndroidJUnitRunner
    $runnerExit = $LASTEXITCODE
    $result | Tee-Object -FilePath $log -Append
    if ($runnerExit -ne 0 -or ($result -join "`n") -notmatch '(?m)^OK \(1 test\)\r?$') { throw "Native $Workflow phase $Phase failed; inspect $log" }
}
function Stop-Helper($Helper) {
    if ($Helper.HasExited) { return }
    $children = Get-CimInstance Win32_Process | Where-Object { $_.ParentProcessId -eq $Helper.Id }
    foreach ($child in $children) { Stop-Process -Id $child.ProcessId -Force -ErrorAction SilentlyContinue }
    if (-not $Helper.HasExited) { Stop-Process -Id $Helper.Id -Force }
}
function Start-Helper($Fixture, [bool]$Resume = $false) {
    $source = Join-Path $workspace ('test/' + $Fixture[0])
    $arguments = @('"' + $source + '"','"' + (Join-Path $directory $Fixture[1]) + '"')
    if ($Fixture[1] -eq 'gateway' -or $Workflow -eq 'classroom') { $arguments += $Workflow }
    if ($Resume) { $arguments += '--resume' }
    $suffix = if ($Resume) { 'resumed' } else { 'initial' }
    $helper = Start-Process -FilePath $python -ArgumentList $arguments -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $env:TEMP ("$($Fixture[1])-$Workflow-$suffix.stdout.log")) `
        -RedirectStandardError (Join-Path $env:TEMP ("$($Fixture[1])-$Workflow-$suffix.stderr.log"))
    $script:helpers += $helper
    $ready = $false
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        if ($helper.HasExited) { throw "Fixture $($Fixture[0]) exited" }
        try { $ready = (Invoke-WebRequest ("http://127.0.0.1:$($Fixture[2])$($Fixture[3])") -UseBasicParsing -TimeoutSec 1).StatusCode -eq 200 } catch { $ready = $false }
        if ($ready) { break }
        Start-Sleep -Milliseconds 250
    }
    if (-not $ready) { throw "Fixture $($Fixture[0]) did not become ready" }
    return $helper
}
Push-Location (Join-Path $workspace 'help_stu_agent')
try {
    $learningHelper = Start-Helper @('native_account_backend.py','learning',18000,'/')
    $gatewayFixture = @('native_question_gateway.py','gateway',18001,'/native/health')
    $gatewayHelper = Start-Helper $gatewayFixture
    # Let Android's real network monitor validate reachability of the isolated backend.
    # Default Google probes are unavailable on some development networks.
    foreach ($key in 'captive_portal_http_url','captive_portal_https_url') {
        & $adb -s $Serial shell settings put global $key 'http://10.0.2.2:18001/native/connectivity'
        if ($LASTEXITCODE -ne 0) { throw "Cannot configure emulator probe $key" }
    }
    & $adb -s $Serial shell settings put global captive_portal_use_https 0
    if ($LASTEXITCODE -ne 0) { throw 'Cannot configure isolated HTTP network probe' }
    Set-Network $false
    $profileAttempted = $true
    & $gradle --offline :app:assembleDebug :app:assembleDebugAndroidTest '-PLEARNING_API_BASE_URL=http://10.0.2.2:18000/' '-PMAIN_API_BASE_URL=http://10.0.2.2:18001/'
    if ($LASTEXITCODE -ne 0) { throw "Native $Workflow APK build failed" }
    Install-Artifacts
    $cleared = & $adb -s $Serial shell pm clear com.example.help_stu_agent
    if ($LASTEXITCODE -ne 0 -or ($cleared -join "`n") -notmatch '(?m)^Success\r?$') { throw 'Failed to clear disposable test installation' }
    if ($Workflow -eq 'meeting') {
        & $adb -s $Serial shell pm grant com.example.help_stu_agent android.permission.RECORD_AUDIO
        if ($LASTEXITCODE -ne 0) { throw 'Cannot grant microphone permission to the disposable recording test' }
    }
    Set-Content -LiteralPath $log -Value ''
    Set-Network $true
    Invoke-Phase 'login'
    if ($Workflow -eq 'classroom') {
        Write-Output 'Native classroom modes, tools, owned memories and recap verified'
    } elseif ($Workflow -eq 'recommendation') {
        Invoke-Phase 'online'
    } else {
    Set-Network $false
    Invoke-Phase 'offline'
    if ($Workflow -in @('photo','meeting')) {
        & $adb -s $Serial reboot
        if ($LASTEXITCODE -ne 0) { throw 'Cannot reboot the disposable Android emulator' }
        $booted = $false
        for ($attempt = 0; $attempt -lt 120; $attempt++) {
            $boot = & $adb -s $Serial shell getprop sys.boot_completed 2>$null
            if ($LASTEXITCODE -eq 0 -and ($boot -join '').Trim() -eq '1') { $booted = $true; break }
            Start-Sleep -Seconds 1
        }
        if (-not $booted) { throw 'Disposable Android emulator did not finish reboot' }
        Set-Network $false
        Invoke-Phase 'offline_restarted'
    }
    Set-Network $true
    if ($Workflow -eq 'question') {
        Invoke-Phase 'online'
        Set-Network $false
        Invoke-Phase 'offline_clear'
        Set-Network $true
        Invoke-Phase 'clear_online'
    } elseif ($Workflow -eq 'pdf_dag') {
        Invoke-Phase 'partial'
        Set-Network $false
        & $adb -s $Serial shell am force-stop com.example.help_stu_agent
        if ($LASTEXITCODE -ne 0) { throw 'Cannot stop the PDF DAG test process' }
        Stop-Helper $gatewayHelper
        $gatewayHelper = Start-Helper $gatewayFixture $true
        $fixtureHeaders = @{ 'X-Internal-Token' = 'native-acceptance-only-service-key' }
        $recovered = $false
        for ($attempt = 0; $attempt -lt 150; $attempt++) {
            $history = Invoke-RestMethod 'http://127.0.0.1:18000/api/v1/knowledge-cards?user_id=1' -Headers $fixtureHeaders -TimeoutSec 2
            if (@($history).Count -eq 1) { $recovered = $true; break }
            Start-Sleep -Milliseconds 250
        }
        $recoveryAudit = Invoke-RestMethod 'http://127.0.0.1:18001/native/audit' -Headers $fixtureHeaders -TimeoutSec 2
        if (-not $recovered -or $recoveryAudit.pdf_calls.brief -ne 2 -or @($recoveryAudit.pdf_calls.tree).Count -ne 1 -or $recoveryAudit.pdf_calls.elite -ne 1 -or $recoveryAudit.workflow_uploads -ne 2) { throw 'DAG autonomous recovery repeated committed work or needed the phone' }
        Write-Output 'Independent brief finished and published after gateway restart while Android remained offline/stopped'
        Set-Network $true
        Invoke-Phase 'online'
    } elseif ($Workflow -eq 'pdf') {
        Invoke-Phase 'interrupted'
        & $adb -s $Serial shell am force-stop com.example.help_stu_agent
        if ($LASTEXITCODE -ne 0) { throw 'Cannot stop the isolated PDF app process' }
        Stop-Helper $gatewayHelper
        $gatewayHelper = Start-Helper $gatewayFixture $true
        Invoke-Phase 'elite_interrupted'
        Set-Network $false
        & $adb -s $Serial shell am force-stop com.example.help_stu_agent
        if ($LASTEXITCODE -ne 0) { throw 'Cannot stop the PDF app before autonomous Elite recovery' }
        Stop-Helper $gatewayHelper
        $gatewayHelper = Start-Helper $gatewayFixture $true
        # The phone stays offline/stopped: recovery must execute from the server checkpoint alone.
        $eliteRecovered = $false
        $fixtureHeaders = @{ 'X-Internal-Token' = 'native-acceptance-only-service-key' }
        for ($attempt = 0; $attempt -lt 100; $attempt++) {
            $history = Invoke-RestMethod 'http://127.0.0.1:18000/api/v1/elite-ideas?user_id=1' -Headers $fixtureHeaders -TimeoutSec 2
            if (@($history).Count -eq 2) { $eliteRecovered = $true; break }
            Start-Sleep -Milliseconds 200
        }
        if (-not $eliteRecovered) { throw 'Server did not restore both Elite ideas while the phone was offline/stopped' }
        $recoveryAudit = Invoke-RestMethod 'http://127.0.0.1:18001/native/audit' -Headers $fixtureHeaders -TimeoutSec 2
        if ($recoveryAudit.pdf_calls.elite -ne 1 -or $recoveryAudit.elite_structure_calls -ne 1 -or $recoveryAudit.pdf_starts -ne 3) { throw 'Server repeated an already committed Elite model result' }
        if (@($recoveryAudit.elite_image_calls).Count -ne 6 -or @($recoveryAudit.elite_image_calls.prompt_sha256 | Select-Object -Unique).Count -ne 6) { throw 'Server regenerated a previously committed Elite image' }
        Write-Output 'Server checkpoint restored two SQL Elite ideas while Android was offline/stopped; no model regeneration'
        Set-Network $true
        Invoke-Phase 'online'
    } elseif ($Workflow -eq 'meeting') {
        Invoke-Phase 'interrupted'
        Set-Network $false
        & $adb -s $Serial shell am force-stop com.example.help_stu_agent
        if ($LASTEXITCODE -ne 0) { throw 'Cannot stop the isolated meeting app process' }
        Stop-Helper $gatewayHelper
        $fixtureHeaders = @{ 'X-Internal-Token' = 'native-acceptance-only-service-key' }
        $history = Invoke-RestMethod 'http://127.0.0.1:18000/api/v1/meeting-memos?user_id=1' -Headers $fixtureHeaders -TimeoutSec 2
        if (@($history).Count -ne 0) { throw 'Expected the accepted gateway result before SQL publication' }
        if ($MeetingEarlyReinstall) { Remove-Installation }
        $gatewayHelper = Start-Helper $gatewayFixture $true
        $recovered = $false
        for ($attempt = 0; $attempt -lt 40; $attempt++) {
            $history = Invoke-RestMethod 'http://127.0.0.1:18000/api/v1/meeting-memos?user_id=1' -Headers $fixtureHeaders -TimeoutSec 2
            if (@($history).Count -eq 1) { $recovered = $true; break }
            Start-Sleep -Milliseconds 250
        }
        $recoveryAudit = Invoke-RestMethod 'http://127.0.0.1:18001/native/audit' -Headers $fixtureHeaders -TimeoutSec 2
        if (-not $recovered -or @($recoveryAudit.meeting_calls).Count -ne 1 -or $recoveryAudit.meeting_starts -ne 2) { throw 'Meeting gateway did not publish the committed result while the phone was absent/stopped' }
        Write-Output 'Gateway restart published the accepted meeting result into SQL without Android or a repeated ASR call'
        if ($MeetingEarlyReinstall) { Install-Artifacts }
        else {
            # A real edit made before the old audio task retries must survive its original ASR snapshot.
            $memo = Invoke-RestMethod ("http://127.0.0.1:18000/api/v1/meeting-memos/" + $history[0].id + '?user_id=1') -Headers $fixtureHeaders -TimeoutSec 2
            $memo.minutes_markdown += "`n- Native later edit"
            $memo.raw_text = $memo.minutes_markdown
            $todos = @(ConvertFrom-Json $memo.todos_json) + 'Native later edit'
            $memo.todos_json = ConvertTo-Json -InputObject $todos -Compress
            $edited = Invoke-RestMethod 'http://127.0.0.1:18000/api/v1/meeting-memos' -Method Post -Headers $fixtureHeaders -ContentType 'application/json' -Body ($memo | ConvertTo-Json -Depth 20) -TimeoutSec 2
            if ($edited.minutes_markdown -ne $memo.minutes_markdown) { throw 'Cannot establish the later meeting edit before Android resumes' }
        }
        Set-Network $true
        if ($MeetingEarlyReinstall) { Invoke-Phase 'early_restore' } else { Invoke-Phase 'online' }
    } else {
        Invoke-Phase 'interrupted'
        Set-Network $false
        & $adb -s $Serial shell am force-stop com.example.help_stu_agent
        if ($LASTEXITCODE -ne 0) { throw 'Cannot stop the isolated photo app process' }
        Stop-Helper $gatewayHelper
        $gatewayHelper = Start-Helper $gatewayFixture $true
        $fixtureHeaders = @{ 'X-Internal-Token' = 'native-acceptance-only-service-key' }
        $history = Invoke-RestMethod 'http://127.0.0.1:18000/api/v1/photos?user_id=1' -Headers $fixtureHeaders -TimeoutSec 2
        $recoveryAudit = Invoke-RestMethod 'http://127.0.0.1:18001/native/audit' -Headers $fixtureHeaders -TimeoutSec 2
        if (@($history).Count -ne 1 -or @($recoveryAudit.photo_calls).Count -ne 1 -or $recoveryAudit.photo_starts -ne 2) { throw 'Photo history was lost or committed analysis repeated across gateway restart' }
        Set-Network $true
        Invoke-Phase 'online'
    }
    }
    Remove-Installation
    Install-Artifacts
    Invoke-Phase 'restore'
} finally {
    try {
        try { Set-Network $true } finally { foreach ($helper in $helpers) { Stop-Helper $helper } }
        if ($profileAttempted) {
            & $gradle --offline :app:testDebugUnitTest :app:assembleDebug :app:assembleDebugAndroidTest
            if ($LASTEXITCODE -ne 0) { throw 'Default APK restoration failed; rebuild without test endpoint properties' }
            Install-Artifacts
            $cleared = & $adb -s $Serial shell pm clear com.example.help_stu_agent
            if ($LASTEXITCODE -ne 0 -or ($cleared -join "`n") -notmatch '(?m)^Success\r?$') { throw 'Failed to clear isolated data after default APK restoration' }
        }
    } finally {
        foreach ($key in $probeSettings.Keys) {
            if ($probeSettings[$key] -eq 'null') { & $adb -s $Serial shell settings delete global $key }
            else { & $adb -s $Serial shell settings put global $key $probeSettings[$key] }
        }
        Pop-Location
    }
}
