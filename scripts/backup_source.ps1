$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$releasesDir = Join-Path $ProjectRoot "releases"
New-Item -ItemType Directory -Force -Path $releasesDir | Out-Null

$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$zipPath = Join-Path $releasesDir ("source_" + $stamp + ".zip")

$stage = Join-Path $env:TEMP ("bookworkshop_src_stage_" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $stage | Out-Null

try {
    foreach ($item in @("app", "scripts", "tests", "BookWorkshop.spec", "README.md", "BLUEPRINT.md", "requirements.txt", ".gitignore")) {
        $src = Join-Path $ProjectRoot $item
        if (Test-Path $src) {
            Copy-Item -Path $src -Destination (Join-Path $stage $item) -Recurse -Force
        }
    }
    Get-ChildItem -Path $stage -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory($stage, $zipPath, [System.IO.Compression.CompressionLevel]::Optimal, $false)
} finally {
    Remove-Item -Path $stage -Recurse -Force -ErrorAction SilentlyContinue
}

Get-ChildItem -Path $releasesDir -Filter "source_*.zip" |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip 5 |
    Remove-Item -Force -ErrorAction SilentlyContinue

Write-Host "[완료] 소스 코드 백업 저장: $zipPath" -ForegroundColor Green
