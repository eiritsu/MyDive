#requires -Version 5.1
param([string]$Python, [switch]$SkipSpeech)
. (Join-Path $PSScriptRoot 'windows-common.ps1')
Assert-WindowsX64
Assert-Node
$root = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $root '.venv-win'
Install-MyDivePython -Python $Python -EnvironmentDir $venv -Project $root -SkipSpeech:$SkipSpeech

Push-Location -LiteralPath (Join-Path $root 'app')
try {
    & npm.cmd ci --include=dev --ignore-scripts --no-fund --no-audit
    if ($LASTEXITCODE) { throw 'npm ci failed.' }
    # Run only the locked local Electron installer; it checks the downloaded binary.
    & node.exe .\node_modules\electron\install.js
    if ($LASTEXITCODE -or -not (Test-Path -LiteralPath '.\node_modules\electron\dist\electron.exe')) {
        throw 'Electron binary missing. Check the network and ELECTRON_SKIP_BINARY_DOWNLOAD.'
    }
} finally { Pop-Location }
Write-Host 'Ready. Run .\scripts\windows-dev.ps1 to open the GUI.'
