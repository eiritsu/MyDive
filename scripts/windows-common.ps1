#requires -Version 5.1
# Shared by the checkout and the installed wheel. No global pip or activation.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Assert-WindowsX64 {
    if ($env:OS -ne 'Windows_NT' -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
        throw 'Use x64 PowerShell on Windows 11 x64.'
    }
}

function Assert-Node {
    & node.exe -e "const [m,n]=process.versions.node.split('.').map(Number); if (process.arch!=='x64'||m<22||(m===22&&n<12)) process.exit(1)"
    if ($LASTEXITCODE) { throw 'Install x64 Node.js >= 22.12 with npm.' }
}

function Install-MyDivePython {
    param([string]$Python, [string]$EnvironmentDir, [string]$Project, [switch]$Packaged, [switch]$SkipSpeech)

    $exe = Join-Path $EnvironmentDir 'Scripts\python.exe'
    $check = "import sys,sysconfig; sys.exit(0 if sysconfig.get_platform() == 'win-amd64' and sys.version_info >= (3,11) else 'Use x64 CPython >= 3.11 (3.12 recommended).')"
    if (-not (Test-Path -LiteralPath $EnvironmentDir)) {
        $selector = @()
        if (-not $Python) {
            if (Get-Command py.exe -ErrorAction SilentlyContinue) {
                $Python = 'py.exe'
                $selector = @('-3.12')
            } else {
                $Python = 'python.exe'
            }
        }
        & $Python @selector -I -B -c $check
        if ($LASTEXITCODE) { throw 'Install Python 3.12 x64 or pass -Python C:\path\to\python.exe.' }
        & $Python @selector -I -B -m venv $EnvironmentDir
        if ($LASTEXITCODE) { throw "Creating $EnvironmentDir failed." }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $EnvironmentDir 'pyvenv.cfg') -PathType Leaf)) {
        throw "Not a virtual environment: $EnvironmentDir"
    }
    & $exe -I -B -c $check
    if ($LASTEXITCODE) { throw "Check the x64 Python in $EnvironmentDir." }

    # Reinstall the local wheel even if only the Electron release tag changed.
    $setup = @'
import subprocess, sys
from pathlib import Path
project = Path(sys.argv[1])
packaged = sys.argv[2] == 'True'
extras = '' if sys.argv[3] == 'True' else '[voice,local-stt]'
if sys.prefix == sys.base_prefix:
    raise SystemExit('Expected a virtual environment')
pip = [sys.executable, '-I', '-B', '-m', 'pip', '--disable-pip-version-check']
if packaged:
    wheel, = project.glob('mydive-*-py3-none-any.whl')
    subprocess.run([*pip, 'install', '--no-deps', '--force-reinstall', str(wheel)], check=True)
    subprocess.run([*pip, 'install', str(wheel) + extras], check=True)
else:
    subprocess.run([*pip, 'install', '-e', '.' + extras], cwd=project, check=True)
subprocess.run([*pip, 'check'], check=True)
'@
    $setup | & $exe -I -B - $Project ($Packaged.IsPresent.ToString()) ($SkipSpeech.IsPresent.ToString())
    if ($LASTEXITCODE) { throw 'MyDive Python dependency installation failed.' }

    # Start a fresh process to pick up the new editable .pth and pywin32 DLLs.
    $verify = @'
import mydive.cli, mydive.desktop_api, win32api, uiautomation
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.graphics.imaging import SoftwareBitmap
from winrt.windows.storage.streams import DataWriter
'@
    $verify | & $exe -I -B -
    if ($LASTEXITCODE) { throw 'MyDive Python import check failed.' }
}
