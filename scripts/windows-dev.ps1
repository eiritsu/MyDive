#requires -Version 5.1
. (Join-Path $PSScriptRoot 'windows-common.ps1')
Assert-WindowsX64
$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $root '.venv-win\Scripts\python.exe'
$app = Join-Path $root 'app'
$electron = Join-Path $app 'node_modules\electron\dist\electron.exe'
if (-not (Test-Path -LiteralPath $exe) -or -not (Test-Path -LiteralPath $electron)) {
    throw 'Run windows-install.ps1 first.'
}

# main.js prefers an installed runtime.json over MYDIVE_PYTHON. Give Electron
# a ready bridge from this checkout instead, on a private ephemeral port.
$launch = @'
import os, subprocess, sys, threading
from http.server import ThreadingHTTPServer
from mydive.desktop_api import DesktopRuntime, make_handler
app, electron = sys.argv[1:]
with ThreadingHTTPServer(('127.0.0.1', 0), make_handler(DesktopRuntime())) as server:
    env = dict(os.environ, MYDIVE_BRIDGE_PORT=str(server.server_port), MYDIVE_PYTHON=sys.executable)
    env.pop('ELECTRON_RUN_AS_NODE', None)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        print('Development bridge: http://127.0.0.1:%d' % server.server_port, flush=True)
        raise SystemExit(subprocess.call([electron, '.'], cwd=app, env=env))
    finally:
        server.shutdown()
'@
$launch | & $exe -I -B - $app $electron
if ($LASTEXITCODE) { throw "MyDive exited with code $LASTEXITCODE." }
