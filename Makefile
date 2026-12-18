PY := .venv/bin/python
CLI := $(PY) -m mydive.cli

.PHONY: install dev brain bridge build-mac build-win doctor demo clean help

help:
	@echo "make install     install Python brain (.venv) + Electron app dependencies"
	@echo "make dev         launch MyDive Electron app (auto-starts Python bridge)"
	@echo "make bridge      run Python desktop bridge standalone on http://127.0.0.1:8766"
	@echo "make brain       run WebSocket brain server on ws://127.0.0.1:8765"
	@echo "make build-mac   package macOS .dmg via electron-builder"
	@echo "make build-win   package Windows .exe (NSIS) via electron-builder"
	@echo "make doctor      check environment, accounts and channels"
	@echo "make demo        dry run with fake:demo"
	@echo "make clean       remove .venv and Electron build output"

install:
	scripts/install.sh

dev:
	cd app && npm start

bridge: $(PY)
	$(CLI) desktop-bridge

brain: $(PY)
	$(CLI) serve

build-mac:
	cd app && npm run dist:mac

build-win:
	cd app && npm run dist:win

doctor: $(PY)
	$(CLI) doctor

demo: $(PY)
	$(CLI) run --provider fake:demo --decider local --text "show me a dry run"

clean:
	rm -rf .venv app/dist app/node_modules
