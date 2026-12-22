param(
    [string]$Repo = "SiwonH/BookWorkshop",
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    Write-Error "GitHub CLI(gh.exe)를 찾을 수 없습니다."
    exit 1
}

if (-not $SkipBuild) {
    & (Join-Path $PSScriptRoot "build_exe.ps1")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$InitFile = Join-Path $ProjectRoot "app\__init__.py"
$Version = "1.0.0"
if ((Get-Content $InitFile -Raw -Encoding UTF8) -match 'APP_VERSION\s*=\s*"([^"]+)"') {
    $Version = $Matches[1]
}
$Tag = "v$Version"
$ExePath = Join-Path $ProjectRoot "BookWorkshop.exe"
if (-not (Test-Path $ExePath)) {
    $DistExe = Join-Path $ProjectRoot "dist\BookWorkshop.exe"
    if (Test-Path $DistExe) {
        $ExePath = $DistExe
    } else {
        Write-Error "BookWorkshop.exe를 찾을 수 없습니다."
        exit 1
    }
}

$BundlePath = Join-Path $ProjectRoot "dist\app_bundle.zip"
python -c "from pathlib import Path; from app.updater import build_app_bundle_zip; build_app_bundle_zip(Path('app'), Path('dist/app_bundle.zip'), version='$Version')" | Out-Null
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $BundlePath)) {
    Write-Error "app_bundle.zip 생성에 실패했습니다."
    exit 1
}

$repoArgs = @()
if ($Repo.Trim()) {
    $repoArgs = @("-R", $Repo.Trim())
}

Write-Host "GitHub Releases 업로드: $Tag ($ExePath + $BundlePath)" -ForegroundColor Cyan
& gh release view $Tag @repoArgs *> $null
if ($LASTEXITCODE -eq 0) {
    & gh release upload $Tag $ExePath $BundlePath --clobber @repoArgs
} else {
    & gh release create $Tag $ExePath $BundlePath --title "BookWorkshop $Tag" --generate-notes @repoArgs
}
if ($LASTEXITCODE -ne 0) {
    Write-Error "GitHub Release 업로드에 실패했습니다. ('gh auth login' 및 저장소 이름을 확인하세요)"
    exit $LASTEXITCODE
}
Write-Host "[완료] GitHub Release $Tag (EXE + app_bundle.zip) 업로드 성공!" -ForegroundColor Green
