<#
.SYNOPSIS
    Run OtomeKairo server directly on Windows using .venv-win.
#>
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $scriptDir "..")).Path
$venvPython = Join-Path $repoRoot ".venv-win\Scripts\python.exe"

if (-not (Test-Path $venvPython)) {
    throw ".venv-win was not found. Run .\scripts\setup_windows_venv.ps1 first."
}

Push-Location $repoRoot
try {
    $env:PYTHONPATH = Join-Path $repoRoot "src"
    & $venvPython -m otomekairo.run
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
