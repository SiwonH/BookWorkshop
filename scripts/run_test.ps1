param(
    [switch]$Exe,
    [switch]$Guest
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$flag = if ($Guest) { "--guest" } else { "--test-mode" }

if ($Exe) {
    $exePath = Join-Path $ProjectRoot "BookWorkshop.exe"
    if (-not (Test-Path $exePath)) {
        Write-Error "BookWorkshop.exe를 찾을 수 없습니다. 먼저 scripts\build_exe.ps1을 실행하세요."
        exit 1
    }
    Write-Host "실행: BookWorkshop.exe $flag" -ForegroundColor Cyan
    & $exePath $flag
} else {
    Write-Host "실행: python -m app.main $flag" -ForegroundColor Cyan
    python -m app.main $flag
}
