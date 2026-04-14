$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

if (-not (Test-Path ".venv311\Scripts\python.exe")) {
    Write-Host "Creating .venv311 with Python 3.11..."
    py -3.11 -m venv .venv311
}

$vsDevCmd = "C:\BuildTools\Common7\Tools\VsDevCmd.bat"
if (-not (Test-Path $vsDevCmd)) {
    throw "VsDevCmd not found at $vsDevCmd. Install Visual Studio Build Tools first."
}

Write-Host "Installing requirements in MSVC-initialized shell..."
$cmd = @(
    "call `"$vsDevCmd`" -arch=x64 -host_arch=x64",
    "where cl",
    "cd /d `"$repoRoot`"",
    "set PYTHONPATH=",
    "set pythonPackages=",
    "set PythonPackages2=",
    ".venv311\Scripts\python.exe -m pip install --upgrade pip",
    ".venv311\Scripts\python.exe -m pip install --no-cache-dir -r requirements.txt",
    ".venv311\Scripts\python.exe -c `"import aubio; print('aubio-ok', aubio.__version__)`""
) -join " && "

cmd /c $cmd

Write-Host ""
Write-Host "Environment ready."
Write-Host "Run:"
Write-Host "  .\.venv311\Scripts\Activate.ps1"
Write-Host "  `$env:PYTHONPATH=''"
Write-Host "  python main.py"
