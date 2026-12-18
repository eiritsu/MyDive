"""Smoke-test only the bundled local service, with no user profile or system Python."""
from pathlib import Path
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

def main():
    res = Path(sys.argv[1]).resolve(strict=True)
    win = sys.platform == "win32"
    py = res / "runtime" / ("python.exe" if win else "bin/python3.12")
    if not py.is_file():
        raise RuntimeError("Bundled interpreter missing")
    with tempfile.TemporaryDirectory(prefix="mydive qa ") as tmp:
        home = Path(tmp)
        cfg = home / ".config/mydive/runtime.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"python": str(home / "broken.exe")}), encoding="utf-8")
        env = {k:v for k,v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "LANG"}}
        env.update(USERPROFILE=tmp, HOME=tmp, APPDATA=tmp, LOCALAPPDATA=tmp, TEMP=tmp, TMP=tmp,
                   PATH=str(home), MYDIVE_BUNDLED="1", MYDIVE_PYTHON=str(home / "broken.exe"))
        if win:
            env["PATH"] += os.pathsep + str(Path(os.environ["SYSTEMROOT"]) / "System32")
        for i in range(2):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            args = [str(py), "-I", "-B", "-X", "utf8", "-u", "-m", "mydive.cli",
                    "desktop-bridge", "--port", str(port)]
            start = time.monotonic()
            proc = subprocess.Popen(args, cwd=py.parent, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                while time.monotonic() - start < 30:
                    if proc.poll() is not None:
                        raise RuntimeError(proc.stderr.read().decode("utf-8", "replace")[-600:])
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    try:
                        conn.request("GET", "/api/health")
                        health = json.loads(conn.getresponse().read())
                        assert health.get("ok") and health["platform"] == sys.platform
                        conn.close()
                        conn.request("GET", "/api/state")
                        model = json.loads(conn.getresponse().read())
                        assert model["builtin_providers"] and "provider" in model["settings"]
                        print(f"PASS {sys.platform} run={i+1} health and model state in {time.monotonic()-start:.2f}s")
                        break
                    except (ConnectionError, TimeoutError):
                        time.sleep(0.15)
                    finally:
                        conn.close()
                else:
                    raise RuntimeError("Local bridge timed out")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                proc.stderr.close()

if __name__ == "__main__":
    main()
