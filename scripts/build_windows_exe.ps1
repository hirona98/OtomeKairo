<#
.SYNOPSIS
    Build OtomeKairo Windows portable executable (--onedir) via PyInstaller and publish it.
.DESCRIPTION
    Builds OtomeKairo.exe into dist\OtomeKairo and publishes it to the target output directory.
    Default output directory is ..\..\Pulish\CocoroAI\OtomeKairo relative to the repository root
    (D:\AliceEncoder\PartnerAI\Pulish\CocoroAI\OtomeKairo in the standard workspace layout).
#>
[CmdletBinding()]
param(
    [string]$OutputDir,
    [string]$OnnxRuntimeWheel,
    [switch]$SetupVenv,
    [switch]$ForceInstall,
    [switch]$CleanData
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $scriptDir "..")).Path
$venvDir = Join-Path $repoRoot ".venv-win"
$venvPython = Join-Path $venvDir "Scripts\python.exe"
$pyinstallerExe = Join-Path $venvDir "Scripts\pyinstaller.exe"
$specFile = Join-Path $repoRoot "packaging\pyinstaller\otomekairo.spec"
$distRoot = Join-Path $repoRoot "dist"
$workRoot = Join-Path $repoRoot "build\pyinstaller"
$stageDir = Join-Path $distRoot "OtomeKairo"

if ([string]::IsNullOrWhiteSpace($OutputDir)) {
    $resolvedOutputDir = [System.IO.Path]::GetFullPath((Join-Path $repoRoot "..\..\Pulish\CocoroAI\OtomeKairo"))
} else {
    $resolvedOutputDir = [System.IO.Path]::GetFullPath($OutputDir)
}

if (-not (Test-Path $specFile)) {
    throw "PyInstaller spec file not found: $specFile"
}

if ($SetupVenv.IsPresent -or $ForceInstall.IsPresent) {
    $setupScript = Join-Path $scriptDir "setup_windows_venv.ps1"
    & $setupScript -ForceInstall:$ForceInstall
    if ($LASTEXITCODE -ne 0) {
        throw "setup_windows_venv.ps1 failed."
    }
}

if (-not (Test-Path $pyinstallerExe)) {
    throw "PyInstaller was not found in .venv-win. Run .\scripts\setup_windows_venv.ps1 (or pass -SetupVenv) first."
}

if (-not $OnnxRuntimeWheel) {
    $OnnxRuntimeWheel = Join-Path $repoRoot "packaging\pyinstaller\onnxruntime-1.32.0-cp312-cp312-win_amd64.whl"
}
$wheel = (Resolve-Path -LiteralPath $OnnxRuntimeWheel).Path
if ([IO.Path]::GetFileName($wheel) -notlike "onnxruntime-*-win_amd64.whl") {
    throw "ONNX Runtime の Windows x64 用 wheel を指定してください。"
}
& $venvPython -m pip install --force-reinstall --no-deps $wheel
if ($LASTEXITCODE -ne 0) {
    throw "ONNX Runtime の wheel をインストールできませんでした。"
}

Write-Host "Building OtomeKairo portable executable (--onedir)..." -ForegroundColor Cyan
Write-Host "  Spec   : $specFile"
Write-Host "  Stage  : $stageDir"
Write-Host "  Output : $resolvedOutputDir"

Push-Location $repoRoot
try {
    & $pyinstallerExe --clean --noconfirm --distpath $distRoot --workpath $workRoot $specFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed with exit code $LASTEXITCODE."
    }
} finally {
    Pop-Location
}

$stagedExe = Join-Path $stageDir "OtomeKairo.exe"
if (-not (Test-Path $stagedExe)) {
    throw "Expected build artifact was not created: $stagedExe"
}

$licenseFile = Join-Path $repoRoot "LICENSE"
if (Test-Path $licenseFile) {
    Copy-Item -LiteralPath $licenseFile -Destination (Join-Path $stageDir "LICENSE") -Force
}
Copy-Item -LiteralPath (Join-Path $repoRoot "packaging\pyinstaller\OtomeKairo-LICENSES.txt") -Destination $stageDir -Force

$normalizedStage = [System.IO.Path]::GetFullPath($stageDir).TrimEnd('\')
$normalizedOutput = $resolvedOutputDir.TrimEnd('\')
$hasPreservedVar = $false

if (-not [string]::Equals($normalizedStage, $normalizedOutput, [System.StringComparison]::OrdinalIgnoreCase)) {
    if (Test-Path $resolvedOutputDir) {
        foreach ($entry in Get-ChildItem -LiteralPath $resolvedOutputDir -Force) {
            if (-not $CleanData.IsPresent -and $entry.PSIsContainer -and [string]::Equals($entry.Name, "var", [System.StringComparison]::OrdinalIgnoreCase)) {
                $hasPreservedVar = $true
                continue
            }
            Remove-Item -LiteralPath $entry.FullName -Recurse -Force
        }
    } else {
        New-Item -ItemType Directory -Path $resolvedOutputDir -Force | Out-Null
    }

    foreach ($entry in Get-ChildItem -LiteralPath $stageDir -Force) {
        Copy-Item -LiteralPath $entry.FullName -Destination $resolvedOutputDir -Recurse -Force
    }
}

$publishedExe = Join-Path $resolvedOutputDir "OtomeKairo.exe"
if (-not (Test-Path $publishedExe)) {
    throw "Published executable not found: $publishedExe"
}

$totalBytes = (Get-ChildItem -LiteralPath $resolvedOutputDir -Recurse -File | Where-Object {
    $_.FullName -notlike (Join-Path $resolvedOutputDir "var\*")
} | Measure-Object -Property Length -Sum).Sum
$totalMiB = [Math]::Round($totalBytes / 1MB, 1)

Write-Host "Build and publish succeeded." -ForegroundColor Green
Write-Host "  Executable : $publishedExe"
Write-Host "  Bundle size: $totalMiB MiB (excluding var\)"
if ($hasPreservedVar) {
    Write-Warning "既存の var\ フォルダを保持しました ($resolvedOutputDir\var)。配布用パッケージを作成する際は var\ を除外するか -CleanData を付けて再ビルドしてください。"
}
