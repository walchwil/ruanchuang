param([string]$PublicUrl = '')
$ErrorActionPreference = 'Stop'
$workspace = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if (!$PublicUrl) { $PublicUrl = (Get-Content (Join-Path $workspace '.demo/public-url.txt') -Raw).Trim() }
$uri = [Uri]$PublicUrl
if ($uri.Scheme -ne 'https' -or !$uri.Host -or $uri.UserInfo -or $uri.AbsolutePath -ne '/' -or $uri.Query -or $uri.Fragment) {
    throw 'PublicUrl must be an HTTPS origin without a path, query, or credentials'
}
$PublicUrl = $PublicUrl.TrimEnd('/') + '/'
$env:JAVA_HOME = Join-Path $workspace '.jdk/dist/jdk-17.0.20.1+1'
$env:ANDROID_HOME = Join-Path $workspace 'android-sdk'
$env:ANDROID_USER_HOME = Join-Path $workspace '.android'
$env:ANDROID_AVD_HOME = Join-Path $workspace '.android/avd'
$env:GRADLE_USER_HOME = Join-Path $workspace '.gradle-home'
$env:TEMP = Join-Path $workspace '.demo/temp'
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Path $env:TEMP -Force | Out-Null
$delivery = Join-Path $workspace ('outputs/network-demo-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
Push-Location (Join-Path $workspace 'help_stu_agent')
try {
    & (Join-Path $env:GRADLE_USER_HOME 'gradle-dist/gradle-9.1.0/bin/gradle.bat') --offline --no-daemon :app:assembleDebug "-PLEARNING_API_BASE_URL=$PublicUrl" "-PMAIN_API_BASE_URL=$PublicUrl" "-POPEN_SOURCE_API_BASE_URL=$PublicUrl"
    if ($LASTEXITCODE -ne 0) { throw 'APK compilation failed' }
    New-Item -ItemType Directory -Path $delivery -Force | Out-Null
    Copy-Item -LiteralPath 'app/build/outputs/apk/debug/app-debug.apk' -Destination (Join-Path $delivery 'teacher-demo.apk')
    $hash = (Get-FileHash (Join-Path $delivery 'teacher-demo.apk') -Algorithm SHA256).Hash
    @{endpoint=$PublicUrl; sha256=$hash; temporary=($uri.Host.EndsWith('.trycloudflare.com'))} | ConvertTo-Json | Set-Content (Join-Path $delivery 'endpoint.json') -Encoding UTF8
    Write-Output "APK: $delivery/teacher-demo.apk"
    Write-Output "Endpoint: $PublicUrl"
    if ($uri.Host.EndsWith('.trycloudflare.com')) { Write-Warning 'Temporary URL: rebuild APK after restarting the tunnel. Use a fixed ngrok dev domain before handoff.' }
} finally { Pop-Location }
