param(
    [string]$Repo = "SiwonH/BookWorkshop",
    [switch]$SkipTests,
    [string]$Notes = ""
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    Write-Error "GitHub CLI(gh.exe)를 찾을 수 없습니다."
    exit 1
}

if (-not $SkipTests) {
    Write-Host "`n[1/3] 단위 + UI 런타임 테스트 실행..." -ForegroundColor Yellow
    python -m unittest discover -s tests -p "test_*.py" -v
    if ($LASTEXITCODE -ne 0) {
        Write-Error "테스트 실패로 번들 업로드를 중단합니다."
        exit 1
    }
}

$InitFile = Join-Path $ProjectRoot "app\__init__.py"
$Version = "1.0.0"
if ((Get-Content $InitFile -Raw -Encoding UTF8) -match 'APP_VERSION\s*=\s*"([^"]+)"') {
    $Version = $Matches[1]
}
$Tag = "v$Version"
$BundlePath = Join-Path $ProjectRoot "dist\app_bundle.zip"

Write-Host "`n[2/3] 경량 코드 번들(app_bundle.zip) 패키징 (v$Version)..." -ForegroundColor Yellow
$bundleInfoJson = python -c "import json; from pathlib import Path; from app.updater import build_app_bundle_zip; print(json.dumps(build_app_bundle_zip(Path('app'), Path('dist/app_bundle.zip'), version='$Version'), ensure_ascii=False))"
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $BundlePath)) {
    Write-Error "app_bundle.zip 생성에 실패했습니다."
    exit 1
}
$bundleInfo = $bundleInfoJson | ConvertFrom-Json
$sizeKb = [math]::Round($bundleInfo.size / 1KB, 1)
Write-Host " -> $BundlePath ($($bundleInfo.file_count)개 파일, $sizeKb KB)" -ForegroundColor Cyan

$repoArgs = @()
if ($Repo.Trim()) {
    $repoArgs = @("-R", $Repo.Trim())
}

Write-Host "`n[3/3] GitHub Releases 업로드 ($Tag): app_bundle.zip" -ForegroundColor Cyan
& gh release view $Tag @repoArgs *> $null
if ($LASTEXITCODE -eq 0) {
    & gh release upload $Tag $BundlePath --clobber @repoArgs
} else {
    if ($Notes.Trim()) {
        & gh release create $Tag $BundlePath --title "BookWorkshop $Tag" --notes $Notes @repoArgs
    } else {
        & gh release create $Tag $BundlePath --title "BookWorkshop $Tag" --generate-notes @repoArgs
    }
}
if ($LASTEXITCODE -ne 0) {
    Write-Error "GitHub Release 번들 업로드에 실패했습니다."
    exit $LASTEXITCODE
}
Write-Host "[완료] GitHub Release $Tag 에 app_bundle.zip ($sizeKb KB) 업로드 성공!" -ForegroundColor Green
