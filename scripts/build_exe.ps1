$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$InitFile = Join-Path $ProjectRoot "app\__init__.py"
$Version = "1.0.0"
if (Test-Path $InitFile) {
    $initText = Get-Content $InitFile -Raw -Encoding UTF8
    if ($initText -match 'APP_VERSION\s*=\s*"([^"]+)"') {
        $Version = $Matches[1]
    }
}

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host " [BookWorkshop Lite v$Version] EXE 빌드 시작" -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan

if (-not (Test-Path "BookWorkshop.spec")) {
    Write-Error "BookWorkshop.spec 파일을 찾을 수 없습니다."
    exit 1
}

Write-Host "`n[1/5] 전체 단위 + UI 런타임 테스트 실행..." -ForegroundColor Yellow
python -m unittest discover -s tests -p "test_*.py" -v
if ($LASTEXITCODE -ne 0) {
    Write-Error "테스트 실패로 빌드를 중단합니다."
    exit 1
}

Write-Host "`n[2/5] PyInstaller 빌드 실행 (BookWorkshop.spec)..." -ForegroundColor Yellow
pyinstaller --clean -y BookWorkshop.spec
if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller 컴파일에 실패했습니다."
    exit 1
}

$distExe = Join-Path $ProjectRoot "dist\BookWorkshop.exe"
if (-not (Test-Path $distExe)) {
    Write-Error "dist\BookWorkshop.exe가 생성되지 않았습니다."
    exit 1
}

Write-Host "`n[3/5] 빌드된 EXE 자가진단(--self-test) 실행..." -ForegroundColor Yellow
$probeJson = Join-Path $env:TEMP ("bookworkshop_selftest_" + [guid]::NewGuid().ToString("N") + ".json")
try {
    & $distExe --self-test $probeJson | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $probeJson)) {
        Write-Error "BookWorkshop.exe 자가진단에 실패했습니다 (exit=$LASTEXITCODE)."
        exit 1
    }
    $result = Get-Content $probeJson -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $result.ok) {
        Write-Error "BookWorkshop.exe 자가진단 오류: $($result.error)"
        exit 1
    }
} finally {
    Remove-Item -Path $probeJson -Force -ErrorAction SilentlyContinue
}

Write-Host "`n[4/5] 직전 정상 EXE 백업 (releases/) 및 루트 교체..." -ForegroundColor Yellow
$targetExe = Join-Path $ProjectRoot "BookWorkshop.exe"
$releasesDir = Join-Path $ProjectRoot "releases"
New-Item -ItemType Directory -Force -Path $releasesDir | Out-Null
if (Test-Path $targetExe) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $prevPath = Join-Path $releasesDir ("BookWorkshop_prev_" + $stamp + ".exe")
    Copy-Item -Path $targetExe -Destination $prevPath -Force
    Get-ChildItem -Path $releasesDir -Filter "BookWorkshop_prev_*.exe" |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 5 |
        Remove-Item -Force -ErrorAction SilentlyContinue
}
$rootReplaced = $true
try {
    Copy-Item -Path $distExe -Destination $targetExe -Force -ErrorAction Stop
} catch {
    $rootReplaced = $false
    Write-Warning "현재 실행 중인 BookWorkshop.exe가 열려 있어 루트 파일 교체를 건너뛰었습니다. 앱을 닫은 뒤 $distExe 를 복사하세요."
}

Write-Host "`n[5/5] 완료 요약" -ForegroundColor Yellow
$summaryExe = if ($rootReplaced -and (Test-Path $targetExe)) { $targetExe } else { $distExe }
$fileInfo = Get-Item $summaryExe
$sizeMb = [math]::Round($fileInfo.Length / 1MB, 2)

Write-Host "==================================================" -ForegroundColor Green
if ($rootReplaced) {
    Write-Host " [성공] BookWorkshop.exe (v$Version) 빌드 및 자가진단 통과!" -ForegroundColor Green
} else {
    Write-Host " [부분 성공] dist\BookWorkshop.exe (v$Version) 빌드 및 자가진단 통과 (루트 EXE 사용 중으로 교체 보류)" -ForegroundColor Yellow
}
Write-Host " 위치: $summaryExe" -ForegroundColor Green
Write-Host " 크기: $sizeMb MB" -ForegroundColor Green
Write-Host " 백업: $releasesDir (최근 5개 유지)" -ForegroundColor Green
Write-Host "==================================================" -ForegroundColor Green
