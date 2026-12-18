#requires -Version 5.1
param([switch]$CheckOnly)
. (Join-Path $PSScriptRoot 'windows-common.ps1')
Assert-WindowsX64
Assert-Node
$app = Join-Path (Split-Path -Parent $PSScriptRoot) 'app'
Push-Location -LiteralPath $app
try {
    if ($CheckOnly) { & node.exe .\build-native.cjs --check }
    else { & node.exe .\build-native.cjs }
    if ($LASTEXITCODE) { throw 'Native Windows build failed.' }
} finally { Pop-Location }
