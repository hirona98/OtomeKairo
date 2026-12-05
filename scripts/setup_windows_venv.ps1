<#
.SYNOPSIS
    Set up the Windows Python 3.12+ virtual environment (.venv-win) for OtomeKairo.
#>
[CmdletBinding()]
param(
    [switch]$ForceInstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $scriptDir "..")).Path
$venvDir = Join-Path $repoRoot ".venv-win"
$venvPython = Join-Path $venvDir "Scripts\python.exe"

function Test-PythonVersion312Plus {
    param([string]$PythonExe)
    $output = & $PythonExe -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}'); raise SystemExit(0 if sys.version_info >= (3, 12) else 1)"
    return @{
        Ok = ($LASTEXITCODE -eq 0)
        Version = ($output | Select-Object -First 1)
    }
}

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue

if (-not (Test-Path $venvPython)) {
    Write-Host "Creating Windows virtual environment (.venv-win)..." -ForegroundColor Cyan
    if ($null -ne $uvCmd) {
        & $uvCmd.Source venv --python 3.12 --seed --link-mode=copy $venvDir
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to create .venv-win via uv."
        }
    } else {
        $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
        if ($null -eq $pyLauncher) {
            throw "Python 3.12+ is required. Install Python 3.12+ or uv and re-run this script."
        }
        & $pyLauncher.Source -3.12 -m venv $venvDir
        if ($LASTEXITCODE -ne 0) {
            throw "Python 3.12 was not found via 'py -3.12'. Install Python 3.12+ or uv and re-run this script."
        }
    }
}

$versionCheck = Test-PythonVersion312Plus -PythonExe $venvPython
if (-not $versionCheck.Ok) {
    throw ".venv-win uses Python $($versionCheck.Version), but Python 3.12+ is required. Remove .venv-win and re-run."
}

$pyinstallerExe = Join-Path $venvDir "Scripts\pyinstaller.exe"
$needsInstall = $ForceInstall.IsPresent -or (-not (Test-Path $pyinstallerExe))
if (-not $needsInstall) {
    & $venvPython -c "import otomekairo, cryptography, sqlite_vec, onnxruntime, kaldi_native_fbank, litellm, yaml, tzdata" 2>$null
    if ($LASTEXITCODE -ne 0) {
        $needsInstall = $true
    }
}

if ($needsInstall) {
    Write-Host "Installing OtomeKairo and Windows build dependencies into .venv-win..." -ForegroundColor Cyan
    if ($null -ne $uvCmd) {
        & $uvCmd.Source pip install --link-mode=copy --python $venvPython -e "$($repoRoot)[windows-build]"
    } else {
        & $venvPython -m pip install --upgrade pip
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to upgrade pip in .venv-win."
        }
        & $venvPython -m pip install -e "$($repoRoot)[windows-build]"
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to install dependencies into .venv-win."
    }
} else {
    Write-Host ".venv-win is already ready (Python $($versionCheck.Version)). Use -ForceInstall to reinstall." -ForegroundColor Green
}

Write-Host "Windows venv ready: $venvPython (Python $($versionCheck.Version))" -ForegroundColor Green
