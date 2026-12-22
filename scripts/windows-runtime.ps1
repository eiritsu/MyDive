#requires -Version 5.1
param([string]$Python, [switch]$SkipSpeech, [switch]$Apply)
. (Join-Path $PSScriptRoot 'windows-common.ps1')
Assert-WindowsX64
if (@(Get-ChildItem -LiteralPath $PSScriptRoot -File -Filter 'mydive-*-py3-none-any.whl').Count -ne 1) {
    throw 'Run the copy in the installed MyDive resources directory.'
}
$venv = Join-Path $env:LOCALAPPDATA 'MyDiveRuntime\0.3.1-rt.1'
$config = Join-Path $env:USERPROFILE '.config\mydive\runtime.json'
if (-not $Apply) {
    Write-Host "Preview only. Re-run with -Apply to install in $venv and update $config."
    return
}
Install-MyDivePython -Python $Python -EnvironmentDir $venv -Project $PSScriptRoot -Packaged -SkipSpeech:$SkipSpeech
$exe = Join-Path $venv 'Scripts\python.exe'
$src = Join-Path $venv 'Lib\site-packages'
# JSON.parse in main.js expects UTF-8 without BOM. Preserve unknown keys.
$register = @'
import json, os, shutil, sys, tempfile, uuid
from pathlib import Path
config, src = map(Path, sys.argv[1:])
config.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(config.read_text(encoding='utf-8-sig')) if config.exists() else {}
if not isinstance(data, dict):
    raise SystemExit('Expected a JSON object in runtime.json')
settings = dict(data, python=sys.executable, src=str(src))
raw = json.dumps(settings, ensure_ascii=False, indent=2).encode('utf-8')
if not config.exists() or config.read_bytes() != raw:
    if config.exists():
        backup = config.with_suffix('.' + uuid.uuid4().hex + '.bak')
        shutil.copyfile(config, backup)
        print('Previous runtime:', backup)
    tmp = tempfile.NamedTemporaryFile(dir=config.parent, delete=False)
    try:
        with tmp:
            tmp.write(raw)
        os.replace(tmp.name, config)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
'@
$register | & $exe -I -B - $config $src
if ($LASTEXITCODE) { throw 'Registering Python failed. Check runtime.json.' }
Write-Host 'Runtime ready. Start MyDive from the Start menu.'
