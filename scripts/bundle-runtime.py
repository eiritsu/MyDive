"""Build an app-private CPython tree from a clean standalone distribution."""
import argparse
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
WIN = sys.platform == "win32"
MIRRORS = ("https://pypi.tuna.tsinghua.edu.cn/simple",
           "https://mirrors.aliyun.com/pypi/simple/", "https://pypi.org/simple")


def interpreter(dest):
    if sys.version_info[:2] != (3, 12) or (sys.platform, platform.machine().lower()) not in {
        ("win32", "amd64"), ("darwin", "arm64")} :
        raise RuntimeError("Use standalone macOS arm64 or Windows x64 CPython 3.12")
    base = Path(sys.base_prefix).resolve()
    lib = Path("Lib" if WIN else "lib/python3.12")
    exe = Path("python.exe" if WIN else "bin/python3.12")
    if not (base / lib / "os.py").is_file():
        raise RuntimeError("Expected a full standalone Python distribution")
    (dest / exe.parent).mkdir(exist_ok=True, parents=True)
    shutil.copy2(base / exe, dest / exe)
    ignore = shutil.ignore_patterns("site-packages", "__pycache__", "*.pyc", "*.pyo",
                                    "idlelib", "turtledemo", "test", "tests", "*.a", "*.pdb", ".DS_Store")
    shutil.copytree(base / lib, dest / lib, ignore=ignore)
    if WIN:
        shutil.copytree(base / "DLLs", dest / "DLLs", ignore=ignore)
        for pattern in ("python3*.dll", "vcruntime*.dll", "msvcp*.dll", "LICENSE*.txt"):
            for source in base.glob(pattern):
                shutil.copy2(source, dest / source.name)
        if not (dest / "python312.dll").is_file():
            raise RuntimeError("Python DLL missing")
    else:
        for source in (base / "lib").glob("*.dylib"):
            shutil.copy2(source, dest / "lib" / source.name)
    if not any(dest.rglob("LICENSE*.txt")):
        raise RuntimeError("Missing CPython license")
    return dest / exe, dest / lib / "site-packages"


def dependencies(folder):
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    req = list(meta["dependencies"])
    for extra in ("local-stt", "voice"):
        req.extend(meta["optional-dependencies"][extra])
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith(("UV_", "PIP_", "PYTHON"))}
    env.update(PIP_CONFIG_FILE=os.devnull, UV_HTTP_TIMEOUT="25", UV_HTTP_RETRIES="1")
    for host in MIRRORS:
        print("Dependency index:", host, flush=True)
        with tempfile.TemporaryDirectory(dir=folder.parent) as work:
            if WIN:
                cmd = [sys.executable, "-I", "-B", "-m", "pip", "--disable-pip-version-check",
                       "install", "--no-compile", "--retries", "1", "--timeout", "25", "--no-input"]
            else:
                cmd = ["uv", "--no-config", "pip", "install", "--python", sys.executable,
                       "--link-mode", "copy"]
            result = subprocess.run([*cmd, "--index-url", host, "--only-binary=:all:",
                                     "--target", work, *req], env=env)
            if result.returncode == 0:
                shutil.copytree(work, folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "direct_url.json"))
                return
    raise RuntimeError("No complete wheel set available")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    dest = parser.parse_args().output.absolute()
    if dest.is_symlink() or dest.exists():
        raise RuntimeError("Choose a new output directory")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        tree = Path(tmp) / "runtime"
        exe, site = interpreter(tree)
        dependencies(site)
        src = ROOT / "src" / "mydive"
        for path in [*src.rglob("*.py"), src / "tested_models.json"]:
            target = site / "mydive" / path.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        shutil.copyfile(ROOT / "LICENSE", tree / "MyDive-LICENSE.txt")
        if any(p.is_symlink() for p in tree.rglob("*")):
            raise RuntimeError("Runtime must be self-contained")
        smoke = ("import sys, pathlib, ssl, sqlite3, mydive.cli, mydive.desktop_api, mcp, "
                 "onnxruntime, onnx_asr, sherpa_onnx, PIL, websockets, mss; "
                 "p=pathlib.Path(sys.prefix).resolve(); "
                 "assert pathlib.Path(sys.executable).resolve().is_relative_to(p); "
                 "assert pathlib.Path(mydive.cli.__file__).resolve().is_relative_to(p); "
                 "assert all(pathlib.Path(d).resolve().is_relative_to(p) for d in sys.path); ")
        smoke += ("import win32api, uiautomation, winrt.windows.media.ocr" if WIN else
                  "import Quartz, Vision, ScreenCaptureKit")
        subprocess.run([str(exe), "-I", "-B", "-X", "utf8", "-c", smoke], check=True, cwd=tmp)
        tree.rename(dest)
        print("Runtime verified:", dest)


if __name__ == "__main__":
    main()
