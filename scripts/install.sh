#!/bin/sh
# Cross-platform setup: Python brain (.venv) + Electron app dependencies.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

VENV="$ROOT/.venv"
UV="$(command -v uv || true)"
if [ ! -x "$VENV/bin/python" ]; then
  if [ -n "$UV" ]; then
    "$UV" venv --quiet --python ">=3.11" "$VENV"
  else
    python3 -m venv "$VENV"
  fi
fi

TARGET="$ROOT"
if "$VENV/bin/python" -c 'import sys; sys.exit(0 if (3, 12) <= sys.version_info[:2] < (3, 14) else 1)' 2>/dev/null; then
  TARGET="$ROOT[local-stt]"
fi

if [ -n "$UV" ]; then
  "$UV" pip install --quiet --python "$VENV/bin/python" -e "$TARGET"
else
  "$VENV/bin/python" -m pip install --quiet -e "$TARGET"
fi

# Record Python runtime for packaged MyDive.app / MyDive.exe
mkdir -p "$HOME/.config/mydive"
"$VENV/bin/python" -c 'import json, sys; json.dump({"python": sys.argv[1], "src": sys.argv[2]}, open(sys.argv[3], "w"), indent=2)' \
  "$VENV/bin/python" "$ROOT/src" "$HOME/.config/mydive/runtime.json"

if [ "${1:-}" != "--brain" ]; then
  cd "$ROOT/app"
  export ELECTRON_MIRROR="${ELECTRON_MIRROR:-https://npmmirror.com/mirrors/electron/}"
  export ELECTRON_BUILDER_BINARIES_MIRROR="${ELECTRON_BUILDER_BINARIES_MIRROR:-https://npmmirror.com/mirrors/electron-builder-binaries/}"
  npm install
  [ -f node_modules/electron/path.txt ] || node node_modules/electron/install.js
fi

echo "MyDive ready! Run 'make dev' to launch Electron app."
