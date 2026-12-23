# Soundcious APK Builder (ASCII only)
$ErrorActionPreference = "Stop"

# Активируем venv
$venvActivate = "D:\OLETRON\PythonProjects\Soundcious\.venv\Scripts\Activate.ps1"
if (Test-Path $venvActivate) {
    & $venvActivate
    Write-Host "venv activated"
}

$proj = "D:\Soundcious"
$buildFlutter = "$proj\build\flutter"
$pyproject = "$proj\pyproject.toml"

Write-Host "Fixing pyproject.toml (certifi + minSdk 26)..."
$c = Get-Content $pyproject -Raw
if ($c -notmatch '"certifi"') {
    $c = $c -replace '("flet_audio",)', '$1`n    "certifi",'
}
if ($c -notmatch 'min_sdk_version') {
    $c = $c -replace '(\[tool\.flet\.android\.permission\])', "[tool.flet.android]`nmin_sdk_version = 26`n`n`$1"
}
Set-Content $pyproject $c -Encoding UTF8
Write-Host "pyproject.toml updated"

Write-Host "Cleaning old build..."
Remove-Item -Recurse -Force "$proj\build" -ErrorAction SilentlyContinue

Set-Location $proj
chcp 65001 | Out-Null
$env:PYTHONUTF8 = "1"
$env:PUB_CACHE = "D:\PubCache"

Write-Host "Running flet build apk (will fail on Gradle, that is ok)..."
flet build apk

$gradleProps = "$buildFlutter\android\gradle\wrapper\gradle-wrapper.properties"
if (-not (Test-Path $gradleProps)) {
    Write-Host "ERROR: template not created, check flet output above"
    exit 1
}

Write-Host "Patching Gradle wrapper to 8.14..."
(Get-Content $gradleProps -Raw) -replace "gradle-9\.3\.1-all", "gradle-8.14-all" | Set-Content $gradleProps -Encoding UTF8 -NoNewline

$appGradle = "$buildFlutter\android\app\build.gradle"
if (Test-Path $appGradle) {
    (Get-Content $appGradle -Raw) -replace "minSdkVersion\s+\d+", "minSdkVersion 26" | Set-Content $appGradle -Encoding UTF8
}

$zipCheck = Get-ChildItem "$buildFlutter" -Recurse -Filter "app.zip" | Select-Object -First 1
if ($zipCheck) {
    $mb = [math]::Round($zipCheck.Length/1MB, 2)
    Write-Host "app.zip from Flet: $mb MB at $($zipCheck.FullName)"
} else {
    Write-Host "WARNING: app.zip not found, flet did not package python"
}

Write-Host "Final APK build..."
Set-Location $buildFlutter
flutter build apk --release

Write-Host "DONE. Install with:"
Write-Host "adb install -r D:\Soundcious\build\flutter\build\app\outputs\flutter-apk\app-release.apk"