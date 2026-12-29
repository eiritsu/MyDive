"""Local HTTP + SSE bridge for the cross-platform Electron desktop app (macOS & Windows)."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import uuid
from copy import deepcopy
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .channels import (
    PROTOCOLS,
    CustomChannel,
    fetch_upstream_models,
    load_channels,
    remove_channel,
    upsert_channel,
)
from .config import load_config, split_spec
from . import realtime_settings as rt
from .subscriptions import (
    SUBSCRIPTION_PRESETS,
    SubscriptionAccount,
    load_accounts,
    oauth_login,
    remove_account,
    upsert_account,
)

BUILTIN_PROVIDERS: list[dict[str, Any]] = [
    {"id": "DeepSeek", "vendor": "deepseek", "key_env": "DEEPSEEK_API_KEY", "default_model": "deepseek-chat", "hint": "platform.deepseek.com/api_keys"},
    {"id": "DashScope", "vendor": "dashscope", "key_env": "DASHSCOPE_API_KEY", "default_model": "qwen-vl-max", "hint": "dashscope.console.aliyun.com"},
    {"id": "Zhipu", "vendor": "zhipu", "key_env": "ZHIPU_API_KEY", "default_model": "glm-4v-plus", "hint": "open.bigmodel.cn"},
    {"id": "Moonshot", "vendor": "moonshot", "key_env": "MOONSHOT_API_KEY", "default_model": "kimi-latest", "hint": "platform.moonshot.cn"},
    {"id": "SiliconFlow", "vendor": "siliconflow", "key_env": "SILICONFLOW_API_KEY", "default_model": "Qwen/Qwen2.5-VL-72B-Instruct", "hint": "cloud.siliconflow.cn"},
    {"id": "Volcengine", "vendor": "volcengine", "key_env": "ARK_API_KEY", "default_model": "doubao-1.5-vision-pro-32k", "hint": "console.volcengine.com/ark"},
    {"id": "OpenAI", "vendor": "openai", "key_env": "OPENAI_API_KEY", "default_model": "gpt-5.4", "hint": "platform.openai.com/api-keys"},
    {"id": "Anthropic", "vendor": "anthropic", "key_env": "ANTHROPIC_API_KEY", "default_model": "claude-sonnet-4-5", "hint": "console.anthropic.com/settings/keys"},
    {"id": "Gemini", "vendor": "gemini", "key_env": "GEMINI_API_KEY", "default_model": "gemini-2.5-flash", "hint": "aistudio.google.com/apikey"},
    {"id": "xAI", "vendor": "xai", "key_env": "XAI_API_KEY", "default_model": "grok-4", "hint": "console.x.ai"},
    {"id": "OpenRouter", "vendor": "openrouter", "key_env": "OPENROUTER_API_KEY", "default_model": "google/gemini-2.5-flash", "hint": "openrouter.ai/keys"},
    {"id": "MiniMax", "vendor": "minimax", "key_env": "MINIMAX_API_KEY", "default_model": "MiniMax-M4", "hint": "platform.minimax.io"},
    {"id": "Local", "vendor": "ollama", "key_env": "", "default_model": "qwen2.5vl:7b", "hint": "Ollama localhost:11434"},
    # Reuse the existing OpenAI / Gemini key fields, never infer a live endpoint
    # from a model name in a third-party channel.
    {"id": "OpenAI Realtime", "vendor": "openai-realtime", "key_env": "", "default_model": "gpt-realtime", "hint": "使用 OpenAI 密钥，任务期间发送变化画面"},
    {"id": "Gemini Live", "vendor": "gemini-live", "key_env": "", "default_model": "gemini-4-live", "hint": "使用 Gemini 密钥，任务期间发送变化画面"},
]

LIVE_MODES = ("drive", "background")


def settings_path() -> Path:
    return Path.home() / ".config" / "mydive" / "desktop.json"


def default_settings() -> dict[str, Any]:
    from .extensions import EXTENSION_DEFAULTS

    return {
        **rt.DEFAULTS,
        **EXTENSION_DEFAULTS,
        "execution_strategy": "smart",  # smart (recommended) | planner | realtime
        "provider": "DeepSeek",
        "model": "deepseek-chat",
        "reasoning_effort": "none",  # "" | none | low | medium | high
        "mode": "guide",
        "drive_consent": False,
        "speed": 0.5,
        "max_batches": 0,
        "show_overlay": True,
        "virtual_cursor": True,
        "background_input": False,
        "drawing_on": True,
        "drawings_visible": True,
        "pointer_speed": "normal",
        "confirm_risky": True,
        "countdown": 8,
        "pointer_tolerance": "standard",
        "voice_language": "zh",
        "stt": "whisper:turbo",
        "stt_url": "http://127.0.0.1:8178/v1",
        "stt_api_key": "",
        "stt_model": "whisper-1",
        "hf_endpoint": "https://hf-mirror.com",
        "mic_device_id": "",
        "speak_replies": False,
        "tts_engine": "system",  # system | local | custom
        "tts_voice": "",
        "tts_model": "tts:melo-zh-en",
        "tts_speaker": 0,
        "tts_rate": 1.0,
        "tts_url": "",
        "tts_api_key": "",
        "tts_custom_model": "tts-1",
        "tts_custom_voice": "alloy",
        "decider_mode": "local",  # local | laya | systemone | same | provider | custom
        "laya_url": "http://127.0.0.1:8000/v1",
        "laya_model": "convaiinnovations/laya-multilingual",
        "systemone_url": "http://127.0.0.1:8000",
        "systemone_model": "omlab/VLX-Decide-1.0-2B",
        "systemone_api_key": "",
        "grounding_enabled": False,
        "grounding_url": "http://127.0.0.1:8001/v1",
        "grounding_model": "Qwen/Qwen3.5-4B",
        "grounding_api_key": "",
        "fastpath_enabled": True,
        "semantic_intent_enabled": True,
        "speculative_stt": True,
        "decider_provider": "Local",
        "decider_protocol": "openai-chat",
        "decider_url": "http://127.0.0.1:11434/v1",
        "decider_api_key": "",
        "decider_model": "qwen2.5:3b",
        "shortcut_open": "CommandOrControl+Shift+Space",
        "shortcut_voice": "Alt+Space",
        "shortcut_stop": "CommandOrControl+Shift+Escape",
        "capture_mode": "screen",
        "let_model_see": False,
        "memory_enabled": True,
        "theme": "system",
        "mcp_http_port": 8767,
        "mcp_http_autostart": False,
        "mcp_token": "",
        "mcp_no_auth": False,
        "mcp_lan_share": False,
        "mcp_mode": "tools",  # tools | agent
        "api_keys": {},
    }


def _default_model(provider: str) -> str:
    for item in BUILTIN_PROVIDERS:
        if item["id"].lower() == provider.strip().lower():
            return item["default_model"]
    return ""


def _normalize_mode(settings: dict[str, Any]) -> None:
    # Auto-migrate removed Demo default to a real provider
    if split_spec(str(settings.get("provider") or ""))[0] in ("demo", "fake"):
        settings["provider"] = "DeepSeek"
        settings["model"] = "deepseek-chat"
        settings.update(mode="guide", drive_consent=False)
    settings["drive_consent"] = settings.get("drive_consent") is True
    if settings.get("mode") == "dry-run":
        settings["mode"] = "guide"
    if not settings["drive_consent"] and settings.get("mode") in LIVE_MODES:
        settings["mode"] = "guide"
    settings["laya_model"] = str(settings.get("laya_model") or "convaiinnovations/laya-multilingual").strip()
    strategy = str(settings.get("execution_strategy") or "smart").strip().lower()
    if strategy not in ("smart", "planner", "realtime"):
        strategy = "smart"
    settings["execution_strategy"] = strategy
    if strategy == "planner":
        settings["realtime_enabled"] = False
    elif strategy == "realtime":
        settings["realtime_enabled"] = True


def _resolve_execution_route(
    settings: dict[str, Any],
    spec: str,
    prompt: str,
    run_mode: str,
    source: str,
    *,
    force_planner: bool = False,
) -> tuple[str, str]:
    """Resolve (route_kind, realtime_engine) according to v0.3.0 execution_strategy.

    - smart (default): Dual-brain collaboration — when a Realtime key is configured, use the
      low-latency Realtime engine (2-4s/step + OCR-diff & blank-chat guards) for live GUI hands
      (drive/background), backed by Main Planner for post-synthesis and automatic fallback on error.
      Guide-mode visual Q&A and environments without a Realtime key automatically use Main Planner.
    - planner: Always use Main Planner Brain (highest vision/reasoning fidelity per step).
    - realtime: Always use Realtime direct execution when configured (falls back to Planner if no key).
    """
    if force_planner:
        return ("planner", "")
    from .desktop_engine import select_route

    base = select_route(prompt, spec, run_mode)
    strategy = str(settings.get("execution_strategy") or "smart").strip().lower()
    engine = str(settings.get("realtime_engine") or "openai")
    has_rt_key = bool(rt.key_for(settings, engine))

    if strategy == "planner":
        return ("planner", "")
    if strategy == "realtime":
        if has_rt_key:
            return ("realtime", engine)
        return (base.kind, "")
    # smart (default): fast Realtime hands for live execution when available, Planner for guide/fallback/synthesis
    if has_rt_key and settings.get("realtime_enabled", True) and run_mode in LIVE_MODES:
        return ("realtime", engine)
    return (base.kind if base.kind != "realtime" else "planner", "")


def _planner_vision_status(settings: dict[str, Any]) -> dict[str, Any]:
    """Best-effort check whether the configured Main Planner model supports multimodal vision."""
    provider = str(settings.get("provider") or "").strip()
    model = str(settings.get("model") or "").strip()
    low = model.lower()
    # 1. Check saved upstream channel metadata first
    if provider.startswith("channel:"):
        cid = provider.split(":", 1)[1]
        for ch in load_channels():
            if ch.id == cid:
                meta = (getattr(ch, "model_metadata", None) or {}).get(model)
                if isinstance(meta, dict) and isinstance(meta.get("supports_images"), bool):
                    return {"supported": bool(meta["supports_images"]), "known": True, "model": model}
    # 2. Check well-known text-only vs vision-capable families
    text_only_hints = ("deepseek-chat", "deepseek-reasoner", "deepseek-r1", "o1-mini", "text-embedding", "whisper")
    if any(h in low for h in text_only_hints):
        return {"supported": False, "known": True, "model": model}
    vision_hints = (
        "gpt-4o", "gpt-4.1", "gpt-5", "gpt-6", "o3", "o4", "claude-3", "claude-4", "claude-sonnet", "claude-opus",
        "gemini", "qwen-vl", "qwen2.5-vl", "qwen3", "glm-4v", "glm-4.5", "doubao", "vision", "vl", "kimi",
        "deepseek-v4", "llama-4", "pixtral", "llava", "internvl", "minimax",
    )
    if any(h in low for h in vision_hints):
        return {"supported": True, "known": True, "model": model}
    return {"supported": True, "known": False, "model": model}


def load_settings() -> dict[str, Any]:
    out = default_settings()
    p = settings_path()
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("provider", ""), str):
                out.update(raw)
                # A partial older config must not inherit the Demo model.
                if "model" in raw and "provider" not in raw:
                    out["provider"] = "DeepSeek"
                if "model" not in raw:
                    out["model"] = _default_model(out["provider"])
                rt.migrate(out, raw)
        except (OSError, ValueError):
            pass
    _normalize_mode(out)
    return out


def save_settings(data: dict[str, Any]) -> dict[str, Any]:
    merged = load_settings()
    if "provider" in data and data["provider"] != merged["provider"] and "model" not in data:
        merged["model"] = _default_model(data["provider"])
    for k, v in data.items():
        if k == "api_keys":
            if not isinstance(v, dict):
                raise ValueError("api_keys must be an object")
            keys = dict(merged.get("api_keys") or {})
            for ek, ev in v.items():
                if ev:
                    keys[str(ek)] = str(ev)
                else:
                    keys.pop(str(ek), None)
            merged["api_keys"] = keys
        elif k in merged:
            merged[k] = v
    if "provider" in data:
        rt.migrate(merged, data)
    _normalize_mode(merged)
    need_rt_key = (
        merged.get("execution_strategy") == "realtime"
        and (bool(data.keys() & (set(rt.DEFAULTS.keys()) | {"execution_strategy"})) or "api_keys" in data)
    )
    rt.validate(merged, require_key=need_rt_key)
    p = settings_path()
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Create with owner-only permissions before writing keys, then publish atomically.
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent, delete=False)
    try:
        with tmp:
            json.dump(merged, tmp, ensure_ascii=False, indent=2)
        os.replace(tmp.name, p)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return merged


def resolve_spec(provider: str, model: str) -> str:
    p = provider.strip()
    m = model.strip()
    if p.startswith("channel:") or p.startswith("sub:"):
        return f"{p}:{m}" if m else p
    for item in BUILTIN_PROVIDERS:
        if item["id"].lower() == p.lower():
            return f"{item['vendor']}:{m or item['default_model']}"
    return f"{p}:{m}" if m else p


def _permission_status(module: str, name: str) -> str:
    try:
        result = getattr(import_module(module), name)()
    except Exception:
        return "unknown"
    if type(result) in (bool, int) and result in (0, 1):
        return "granted" if result else "denied"
    return "unknown"


def _electron_permission_status() -> dict[str, str] | None:
    url = os.environ.get("MYDIVE_CAPTURE_URL", "").strip()
    if not url:
        return None
    import urllib.request

    token = os.environ.get("MYDIVE_CAPTURE_TOKEN", "").strip()
    req = urllib.request.Request(
        f"{url.rstrip('/')}/status",
        headers={"X-MyDive-Token": token} if token else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict):
            return {k: str(v) for k, v in data.items()}
    except Exception:
        return None
    return None


def _full_disk_access_status() -> str:
    """Silent macOS Full Disk Access probe without triggering any user prompt."""
    if sys.platform != "darwin":
        return "unsupported"
    probes = (
        Path("/Library/Application Support/com.apple.TCC/TCC.db"),
        Path.home() / "Library" / "Mail",
        Path.home() / "Library" / "Safari" / "Bookmarks.plist",
        Path.home() / "Library" / "Messages" / "chat.db",
    )
    saw_denied = False
    for p in probes:
        try:
            if p.is_dir():
                os.listdir(p)
            else:
                with p.open("rb") as f:
                    f.read(1)
            return "granted"
        except PermissionError:
            saw_denied = True
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno in (1, 13):  # EPERM / EACCES
                saw_denied = True
    return "denied" if saw_denied else "unknown"


def desktop_permissions(*, check_accessibility: bool = True) -> dict[str, str]:
    """Silent probes in the process that actually captures and posts events."""
    if sys.platform != "darwin":
        return {"screen": "unsupported", "accessibility": "unsupported", "full_disk": "unsupported"}
    host = _electron_permission_status()
    screen = (
        host["screen"]
        if host and host.get("screen") in ("granted", "denied", "not-determined", "restricted")
        else _permission_status("Quartz", "CGPreflightScreenCaptureAccess")
    )
    return {
        "screen": screen,
        "accessibility": (
            _permission_status("ApplicationServices", "AXIsProcessTrusted")
            if check_accessibility else "unknown"
        ),
        "full_disk": _full_disk_access_status(),
    }


def _preflight(live: bool) -> None:
    permissions = desktop_permissions(check_accessibility=live)
    missing = []
    if permissions["screen"] in ("denied", "not-determined", "restricted"):
        missing.append("屏幕录制")
    if live and permissions["accessibility"] == "denied":
        missing.append("辅助功能")
    if missing:
        raise ValueError(f"请在 macOS 系统设置的“隐私与安全性”中为 MyDive 开启{'、'.join(missing)}权限，并重启 MyDive。")


def _laya_venv_paths() -> tuple[Path, Path, Path]:
    venv_dir = Path.home() / ".mydive" / "laya-venv"
    if sys.platform == "win32":
        return venv_dir, venv_dir / "Scripts" / "python.exe", venv_dir / "Scripts" / "laya-serve.exe"
    return venv_dir, venv_dir / "bin" / "python", venv_dir / "bin" / "laya-serve"


def _find_laya_serve() -> str | None:
    import shutil

    _, _, venv_serve = _laya_venv_paths()
    if venv_serve.is_file():
        return str(venv_serve)
    bin_dir = Path(sys.executable).parent
    candidates = (
        [bin_dir / "laya-serve.exe", bin_dir / "Scripts" / "laya-serve.exe"]
        if sys.platform == "win32"
        else [bin_dir / "laya-serve"]
    )
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which("laya-serve")


def _find_uv_binary() -> str | None:
    import shutil

    found = shutil.which("uv")
    if found:
        return found
    home = Path.home()
    names = ["uv.exe"] if sys.platform == "win32" else ["uv"]
    for base in (home / ".local" / "bin", home / ".cargo" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        for name in names:
            p = base / name
            if p.is_file():
                return str(p)
    return None


def _clean_subprocess_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("PYTHON", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"))
    }


def _laya_installed() -> bool:
    import importlib.util

    if _find_laya_serve():
        return True
    venv_dir, _, _ = _laya_venv_paths()
    if sys.platform == "win32":
        if (venv_dir / "Lib" / "site-packages" / "laya").exists():
            return True
    else:
        for sp in (venv_dir / "lib").glob("python*/site-packages/laya"):
            if sp.exists():
                return True
    return importlib.util.find_spec("laya") is not None


class DesktopRuntime:
    def __init__(self, *, emit_audio: Callable[[dict[str, Any]], None] | None = None) -> None:
        from .history_store import SessionStore
        from .live_voice import LiveVoiceController
        from .quick_index import QuickIndexer

        self.lock = threading.RLock()
        self.history = SessionStore()
        self.quick_index = QuickIndexer()
        self.status = "idle"
        self.status_note = ""
        self.current: dict[str, Any] | None = None
        self.active_tasks: dict[str, dict[str, Any]] = {}
        self.queued_tasks: list[tuple[dict[str, Any], str, dict[str, Any], Any]] = []
        self._controls: dict[str, dict[str, Any]] = {}
        self.recent: list[dict[str, Any]] = self._hydrate_recent()
        self.answer: str = ""
        self.answer_is_error = False
        self._subs: set[queue.Queue[str]] = set()
        self.voice_download: dict[str, Any] = {"model": None, "progress": 0.0, "status": "idle", "error": ""}
        self.tts_download: dict[str, Any] = {"model": None, "progress": 0.0, "status": "idle", "error": ""}
        self._tts_proc: Any = None
        self._tts_tmp: Path | None = None
        self.pending_confirm: dict[str, Any] | None = None
        self._confirm_event: threading.Event | None = None
        self._confirm_allow = False
        self.laya_install: dict[str, Any] = {"status": "idle", "note": "", "error": ""}
        self._laya_proc: Any = None
        self._mcp_proc: Any = None
        self._mcp_lock = threading.Lock()
        self._confirm_lock = threading.Lock()
        self.session_context: list[dict[str, Any]] = []
        self.last_interrupted: dict[str, Any] | None = None
        self._mcp_waiters: dict[str, tuple[queue.Queue, dict[str, Any] | None, str]] = {}
        self.agent_cursor: dict[str, Any] = {"visible": False, "x": 0.0, "y": 0.0, "action": "hide", "label": "", "seq": 0}
        self.live_voice = LiveVoiceController(self, emit_audio=emit_audio)

    def stop_speak(self) -> None:
        with self.lock:
            p = self._tts_proc
            self._tts_proc = None
            tmp = self._tts_tmp
            self._tts_tmp = None
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    def optimize_text(self, text: str, source: str = "desktop") -> str:
        raw = str(text or "").strip()
        if not raw or len(raw) < 2:
            return raw
        settings = load_settings()
        try:
            spec = resolve_spec(settings["provider"], settings["model"])
            cfg = load_config(
                overrides={
                    "provider": spec,
                    "reasoning_effort": str(settings.get("reasoning_effort", "none")),
                }
            )
            from .providers import get_provider
            from .intent import optimize_user_text

            provider = get_provider(spec, cfg)
            return asyncio.run(
                optimize_user_text(
                    raw,
                    provider,
                    language=str(settings.get("voice_language") or "zh"),
                    source=source,
                )
            ) or raw
        except Exception:
            return raw

    @staticmethod
    def _win_no_window() -> dict[str, Any]:
        if sys.platform == "win32":
            import subprocess

            return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
        return {}

    def _play_audio_file(self, audio_path: Path) -> None:
        import subprocess

        if sys.platform == "darwin":
            proc = subprocess.Popen(["/usr/bin/afplay", str(audio_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "win32":
            safe = str(audio_path).replace("'", "''")
            script = f"(New-Object Media.SoundPlayer '{safe}').PlaySync()"
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **self._win_no_window(),
            )
        else:
            audio_path.unlink(missing_ok=True)
            return
        with self.lock:
            self._tts_proc = proc
            self._tts_tmp = audio_path

        def _cleanup() -> None:
            try:
                proc.wait(timeout=120)
            except Exception:
                pass
            audio_path.unlink(missing_ok=True)

        threading.Thread(target=_cleanup, daemon=True).start()

    def speak(
        self,
        text: str,
        voice: str = "",
        rate: float = 1.0,
        *,
        engine: str | None = None,
        model: str | None = None,
        speaker: int | None = None,
    ) -> None:
        import subprocess

        msg = text.strip()
        if not msg:
            return
        self.stop_speak()
        settings = load_settings()
        eng = str(engine if engine is not None else settings.get("tts_engine", "system") or "system").strip().lower()
        r = max(0.6, min(1.8, float(rate or 1.0)))

        if eng == "local":
            from .audio import local_tts

            tts_spec = str(model or settings.get("tts_model") or "tts:melo-zh-en")
            sid = int(speaker if speaker is not None else settings.get("tts_speaker", 0) or 0)
            if local_tts.installed(tts_spec):
                wav = local_tts.synthesize_to_wav(tts_spec, msg, speed=r, sid=sid)
                self._play_audio_file(wav)
                return
            raise ValueError(f"离线 TTS 模型 {tts_spec} 尚未下载，请先点击下载。")

        if eng == "custom":
            import httpx

            base = str(settings.get("tts_url") or "").strip().rstrip("/")
            if not base:
                raise ValueError("请先填写自定义 TTS Base URL。")
            endpoint = base if base.endswith("/audio/speech") else f"{base}/audio/speech"
            hdrs = {"Content-Type": "application/json"}
            key = str(settings.get("tts_api_key") or "").strip()
            if key:
                hdrs["Authorization"] = f"Bearer {key}"
            payload = {
                "model": str(settings.get("tts_custom_model") or "tts-1"),
                "input": msg,
                "voice": str(settings.get("tts_custom_voice") or "alloy"),
                "response_format": "wav",
                "speed": r,
            }
            resp = httpx.post(endpoint, headers=hdrs, json=payload, timeout=30.0, follow_redirects=True)
            resp.raise_for_status()
            fd, tmp_path = tempfile.mkstemp(prefix="mydive-tts-", suffix=".wav")
            with os.fdopen(fd, "wb") as f:
                f.write(resp.content)
            self._play_audio_file(Path(tmp_path))
            return

        if sys.platform == "darwin":
            cmd = ["/usr/bin/say", "-r", str(int(180 * r))]
            if voice.strip():
                cmd += ["-v", voice.strip()]
            cmd.append(msg)
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "win32":
            ps_rate = int((r - 1.0) * 6)
            safe_msg = msg.replace("'", "''")
            safe_voice = voice.strip().replace("'", "''")
            v_cmd = f"$s.SelectVoice('{safe_voice}');" if safe_voice else ""
            script = (
                "Add-Type -AssemblyName System.Speech;"
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                f"$s.Rate = {ps_rate}; {v_cmd} $s.Speak('{safe_msg}');"
            )
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **self._win_no_window(),
            )
        else:
            return
        with self.lock:
            self._tts_proc = proc

    def list_tts_voices(self) -> list[dict[str, str]]:
        import subprocess

        out: list[dict[str, str]] = []
        if sys.platform == "darwin":
            try:
                raw = subprocess.check_output(["/usr/bin/say", "-v", "?"], text=True, timeout=5)
                for line in raw.splitlines():
                    parts = line.split("#", 1)[0].strip().split()
                    if len(parts) >= 2:
                        lang = parts[-1]
                        name = " ".join(parts[:-1])
                        if lang.startswith(("zh", "en")):
                            out.append({"name": name, "lang": lang})
            except Exception:
                pass
        elif sys.platform == "win32":
            try:
                raw = subprocess.check_output(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        "Add-Type -AssemblyName System.Speech; "
                        "(New-Object System.Speech.Synthesis.SpeechSynthesizer).GetInstalledVoices() "
                        "| ForEach-Object { $_.VoiceInfo.Name + '|' + $_.VoiceInfo.Culture.Name }",
                    ],
                    text=True,
                    timeout=5,
                    **self._win_no_window(),
                )
                for line in raw.splitlines():
                    if "|" in line:
                        name, lang = line.split("|", 1)
                        out.append({"name": name.strip(), "lang": lang.strip()})
            except Exception:
                pass
        # Put Chinese voices first for convenience
        out.sort(key=lambda v: (0 if v["lang"].lower().startswith("zh") else 1, v["name"]))
        return out

    def start_voice_install(self, model_id: str) -> dict[str, Any]:
        from .audio import local_speech

        with self.lock:
            if self.voice_download.get("status") == "downloading":
                return dict(self.voice_download)
            self.voice_download = {"model": model_id, "progress": 0.0, "status": "downloading", "error": ""}

        def worker() -> None:
            try:
                settings = load_settings()
                if settings.get("hf_endpoint"):
                    os.environ["HF_ENDPOINT"] = str(settings["hf_endpoint"])

                def on_prog(p: float) -> None:
                    with self.lock:
                        self.voice_download["progress"] = round(float(p), 3)

                local_speech.install(model_id, progress=on_prog)
                with self.lock:
                    self.voice_download = {"model": model_id, "progress": 1.0, "status": "done", "error": ""}
            except Exception as exc:
                with self.lock:
                    self.voice_download = {
                        "model": model_id,
                        "progress": self.voice_download.get("progress", 0.0),
                        "status": "error",
                        "error": str(exc),
                    }

        threading.Thread(target=worker, daemon=True).start()
        return dict(self.voice_download)

    def remove_voice_model(self, model_id: str) -> dict[str, Any]:
        from .audio import local_speech

        local_speech.remove(model_id)
        settings = load_settings()
        if settings.get("stt") == model_id:
            fallback = next((k for k in local_speech.all_models() if local_speech.installed(k)), local_speech.DEFAULT)
            save_settings({"stt": fallback})
            self.broadcast()
        return self.snapshot()

    def start_tts_install(self, model_id: str) -> dict[str, Any]:
        from .audio import local_tts

        with self.lock:
            if self.tts_download.get("status") == "downloading":
                return dict(self.tts_download)
            self.tts_download = {"model": model_id, "progress": 0.0, "status": "downloading", "error": ""}

        def worker() -> None:
            try:
                settings = load_settings()
                if settings.get("hf_endpoint"):
                    os.environ["HF_ENDPOINT"] = str(settings["hf_endpoint"])

                def on_prog(p: float) -> None:
                    with self.lock:
                        self.tts_download["progress"] = round(float(p), 3)

                local_tts.install(model_id, progress=on_prog)
                with self.lock:
                    self.tts_download = {"model": model_id, "progress": 1.0, "status": "done", "error": ""}
            except Exception as exc:
                with self.lock:
                    self.tts_download = {
                        "model": model_id,
                        "progress": self.tts_download.get("progress", 0.0),
                        "status": "error",
                        "error": str(exc),
                    }

        threading.Thread(target=worker, daemon=True).start()
        return dict(self.tts_download)

    def remove_tts_model(self, model_id: str) -> dict[str, Any]:
        from .audio import local_tts

        self.stop_speak()
        local_tts.remove(model_id)
        settings = load_settings()
        if settings.get("tts_engine") == "local" and settings.get("tts_model") == model_id:
            fallback = next((k for k in local_tts.all_models() if local_tts.installed(k)), None)
            if fallback:
                save_settings({"tts_model": fallback})
            else:
                save_settings({"tts_engine": "system"})
            self.broadcast()
        return self.snapshot()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self.lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self.lock:
            self._subs.discard(q)

    def broadcast(self) -> None:
        with self.lock:
            if not self._subs:
                return
            payload = json.dumps(self.snapshot(), ensure_ascii=False)
            dead = []
            for q in self._subs:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subs.discard(q)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            settings = load_settings()
            saved_key_envs = sorted(
                k for k, v in (settings.get("api_keys") or {}).items() if v
            ) + [p["key_env"] for p in BUILTIN_PROVIDERS if p["key_env"] and os.environ.get(p["key_env"])]
            keys = set(saved_key_envs) - rt.START_KEYS.keys()
            keys.update(item["key"] for engine, item in rt.ENGINES.items() if rt.key_for(settings, engine))
            return {
                "version": __version__,
                "platform": sys.platform,
                "status": self.status,
                "status_note": self.status_note,
                "current": deepcopy(self.current),
                "active_tasks": [deepcopy(t) for t in self.active_tasks.values()],
                "queued_tasks": [deepcopy(item[0]) for item in self.queued_tasks],
                "recent": self.recent[:15],
                "answer": self.answer,
                "answer_is_error": self.answer_is_error,
                "pending_confirm": deepcopy(self.pending_confirm),
                "last_interrupted": deepcopy(self.last_interrupted),
                "agent_cursor": deepcopy(self.agent_cursor),
                "live_voice": self.live_voice.snapshot(),
                "session_turns": len(self.session_context),
                "session_context": deepcopy(self.session_context[-5:]),
                "history_disk": self._history_disk_stats(),
                "settings": {k: v for k, v in settings.items() if k != "api_keys"},
                "planner_vision": _planner_vision_status(settings),
                "saved_key_envs": sorted(keys),
                "realtime_engines": rt.ENGINES,
                "builtin_providers": [p for p in BUILTIN_PROVIDERS if p["vendor"] not in ("openai-realtime", "gemini-live")],
                "protocols": list(PROTOCOLS),
                "subscription_presets": SUBSCRIPTION_PRESETS,
                "accounts": [asdict(a) for a in load_accounts()],
                "channels": [asdict(c) for c in load_channels()],
            }

    def update_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        # Serialize consent changes with the start check in the threaded server.
        restart_mcp = False
        with self.lock:
            prev = load_settings()
            settings = save_settings(data)
            if (
                self._mcp_proc is not None
                and self._mcp_proc.poll() is None
                and (
                    prev.get("mcp_mode") != settings.get("mcp_mode")
                    or prev.get("mcp_http_port") != settings.get("mcp_http_port")
                    or bool(prev.get("mcp_lan_share", False)) != bool(settings.get("mcp_lan_share", False))
                )
            ):
                restart_mcp = True
            if self.current and self.current["mode"] in LIVE_MODES and not settings["drive_consent"]:
                self.stop_task()
            else:
                self.broadcast()
        if restart_mcp:
            self.stop_mcp_http(persist=False)
            self.start_mcp_http()
        return self.snapshot()

    def resolve_confirm(self, confirm_id: str, allow: bool, skip_rest: bool = False) -> bool:
        with self.lock:
            if not self.pending_confirm or (confirm_id and self.pending_confirm.get("id") != confirm_id):
                return False
            self._confirm_allow = bool(allow)
            if allow and skip_rest:
                tid = self.pending_confirm.get("task_id")
                if tid and tid in self._controls:
                    self._controls[tid]["skip_confirm"] = True
            ev = self._confirm_event
            if ev is not None:
                ev.set()
            return True

    def laya_status(self) -> dict[str, Any]:
        import socket as _sock
        import urllib.request

        settings = load_settings()
        url = str(settings.get("laya_url") or "http://127.0.0.1:8000/v1").strip().rstrip("/")
        installed = _laya_installed()
        inprocess = url.lower() in ("local", "inprocess")
        running = installed if inprocess else False
        if not inprocess:
            parts = urlsplit(url if "://" in url else f"http://{url}")
            h = parts.hostname or "127.0.0.1"
            p = parts.port or (443 if parts.scheme == "https" else 80)
            tcp_open = False
            try:
                with _sock.create_connection((h, p), timeout=0.25):
                    tcp_open = True
            except OSError:
                tcp_open = False
            if tcp_open:
                health_root = url[:-3] if url.endswith("/v1") else url
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                for probe in (f"{health_root}/health", f"{url}/health"):
                    try:
                        with opener.open(probe, timeout=0.8) as r:
                            if r.status < 500:
                                running = True
                                break
                    except Exception:
                        pass
        log_file = Path.home() / ".mydive" / "laya-serve.log"
        log_tail = ""
        if log_file.is_file():
            try:
                raw = log_file.read_text(encoding="utf-8", errors="replace")
                lines = [ln.strip() for ln in raw.replace("\r", "\n").splitlines() if ln.strip()]
                if lines:
                    log_tail = lines[-1][-180:]
            except Exception:
                pass
        start_error = ""
        with self.lock:
            proc = self._laya_proc
            managed = (not inprocess) and proc is not None and proc.poll() is None
            if (not inprocess) and proc is not None and proc.poll() is not None and not running:
                rc = proc.returncode
                if rc not in (0, None, -15):
                    start_error = f"laya-serve 已退出（code={rc}）" + (f"：{log_tail}" if log_tail else "")
            inst = dict(self.laya_install)
        return {
            "installed": installed,
            "inprocess": inprocess,
            "running": running,
            "managed": managed,
            "url": url,
            "model": str(settings.get("laya_model") or ""),
            "install": inst,
            "log_tail": log_tail if managed and not running else "",
            "start_error": "" if inprocess else start_error,
        }

    def start_laya_install(self) -> dict[str, Any]:
        import subprocess

        with self.lock:
            if self.laya_install.get("status") == "installing":
                return dict(self.laya_install)
            self.laya_install = {
                "status": "installing",
                "note": "正在准备独立虚拟环境 ~/.mydive/laya-venv…",
                "error": "",
            }

        def _set_note(msg: str) -> None:
            with self.lock:
                if self.laya_install.get("status") == "installing":
                    self.laya_install["note"] = msg

        def worker() -> None:
            try:
                venv_dir, venv_python, _ = _laya_venv_paths()
                venv_dir.parent.mkdir(parents=True, exist_ok=True)
                env = _clean_subprocess_env()
                win_kw = self._win_no_window()
                uv_bin = _find_uv_binary()

                if not venv_python.is_file():
                    if uv_bin:
                        init_cmd = [uv_bin, "venv", "--python", sys.executable, str(venv_dir)]
                    else:
                        init_cmd = [sys.executable, "-m", "venv", str(venv_dir)]
                    p_venv = subprocess.run(init_cmd, capture_output=True, text=True, timeout=180, env=env, **win_kw)
                    if p_venv.returncode != 0 or not venv_python.is_file():
                        raise RuntimeError((p_venv.stderr or p_venv.stdout or "创建虚拟环境失败").strip()[-300:])

                if not uv_bin:
                    # Ensure pip is available inside the dedicated venv (bundled runtime strips site-packages pip
                    # but ships stdlib ensurepip).
                    p_pip_chk = subprocess.run(
                        [str(venv_python), "-m", "pip", "--version"],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        env=env,
                        **win_kw,
                    )
                    if p_pip_chk.returncode != 0:
                        _set_note("正在初始化内置 pip（ensurepip）…")
                        p_ep = subprocess.run(
                            [str(venv_python), "-m", "ensurepip", "--upgrade"],
                            capture_output=True,
                            text=True,
                            timeout=180,
                            env=env,
                            **win_kw,
                        )
                        if p_ep.returncode != 0:
                            raise RuntimeError((p_ep.stderr or p_ep.stdout or "ensurepip 初始化失败").strip()[-300:])

                _set_note("正在安装 laya[serve]（首次含 PyTorch 约需几分钟）…")
                indexes = [
                    "https://pypi.tuna.tsinghua.edu.cn/simple",
                    "https://mirrors.aliyun.com/pypi/simple/",
                    "https://pypi.org/simple",
                ]
                last_err = "pip install failed"
                installed_ok = False
                for idx in indexes:
                    if uv_bin:
                        cmd = [uv_bin, "pip", "install", "--python", str(venv_python), "--index-url", idx, "laya[serve]"]
                    else:
                        cmd = [
                            str(venv_python),
                            "-m",
                            "pip",
                            "install",
                            "--disable-pip-version-check",
                            "--no-input",
                            "-i",
                            idx,
                            "laya[serve]",
                        ]
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900, env=env, **win_kw)
                    if proc.returncode == 0:
                        installed_ok = True
                        break
                    last_err = (proc.stderr or proc.stdout or last_err).strip()[-300:]
                if not installed_ok:
                    raise RuntimeError(last_err)
                with self.lock:
                    self.laya_install = {"status": "done", "note": "laya[serve] 安装完成", "error": ""}
            except Exception as exc:
                with self.lock:
                    self.laya_install = {"status": "error", "note": "", "error": str(exc)}

        threading.Thread(target=worker, daemon=True).start()
        return dict(self.laya_install)

    def start_laya_server(self) -> dict[str, Any]:
        import subprocess

        with self.lock:
            if self._laya_proc is not None and self._laya_proc.poll() is None:
                return self.laya_status()
        settings = load_settings()
        url = str(settings.get("laya_url") or "http://127.0.0.1:8000/v1").strip()
        if url.lower() in ("local", "inprocess"):
            raise ValueError("当前为 local 进程内直连模式，无需启动独立本地服务。")
        parts = urlsplit(url if "://" in url else f"http://{url}")
        host = parts.hostname or "127.0.0.1"
        port = str(parts.port or 8000)
        exe = _find_laya_serve()
        if not exe:
            raise ValueError("未找到 laya-serve，请先点击「一键安装 Laya」或手动执行 pip install 'laya[serve]'。")
        env = _clean_subprocess_env()
        env["LAYA_HOST"] = host
        env["LAYA_PORT"] = port
        selected_model = str(settings.get("laya_model") or "").strip()
        env["LAYA_MODELS"] = selected_model or "multilingual"
        env["LAYA_DEFAULT_MODEL"] = selected_model or "multilingual"
        env["LAYA_PRELOAD"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        if settings.get("hf_endpoint"):
            env["HF_ENDPOINT"] = str(settings["hf_endpoint"])
        log_path = Path.home() / ".mydive" / "laya-serve.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_path, "wb")
        try:
            proc = subprocess.Popen(
                [exe],
                env=env,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                **self._win_no_window(),
            )
        finally:
            log_fh.close()
        with self.lock:
            self._laya_proc = proc
        return self.laya_status()

    def _hydrate_recent(self) -> list[dict[str, Any]]:
        try:
            rows = self.history.list_sessions(limit=20)
        except Exception:
            return []
        items: list[dict[str, Any]] = []
        for r in rows:
            items.append(
                {
                    "id": r["id"],
                    "title": r["title"],
                    "mode": r["mode"],
                    "route": r["route"],
                    "source": r["source"],
                    "state": r["status"],
                    "failed": r["failed"],
                    "started": r["started_at"],
                    "ended": r["ended_at"],
                    "duration_ms": r["duration_ms"],
                    "steps_count": r["steps_count"],
                    "final_summary": r["summary"],
                    "engine": r["engine"],
                    "model": r["model"],
                    "workspace": r["workspace"],
                    "artifacts": r["artifacts"],
                    "bytes_size": r["bytes_size"],
                    "size_label": r["size_label"],
                    "steps": [],
                }
            )
        return items

    def _history_disk_stats(self) -> dict[str, Any]:
        try:
            return self.history.disk_breakdown()
        except Exception:
            return {
                "files": 0,
                "bytes": 0,
                "session_count": 0,
                "total_bytes": 0,
                "total_label": "0 B",
                "sessions_bytes": 0,
                "sessions_label": "0 B",
                "cache_bytes": 0,
                "cache_label": "0 B",
                "cache_files": 0,
            }

    def list_history(
        self,
        *,
        q: str = "",
        status: str = "all",
        source: str = "all",
        limit: int = 80,
        offset: int = 0,
    ) -> dict[str, Any]:
        items = self.history.list_sessions(q=q, status=status, source=source, limit=limit, offset=offset)
        return {"items": items, "disk": self._history_disk_stats()}

    def get_history_detail(self, session_id: str) -> dict[str, Any] | None:
        return self.history.get_session(session_id)

    def delete_history_item(self, session_id: str) -> dict[str, Any]:
        res = self.history.delete_session(session_id)
        with self.lock:
            self.recent = [r for r in self.recent if str(r.get("id")) != str(session_id)]
        self.broadcast()
        return {**res, "disk": self._history_disk_stats(), "state": self.snapshot()}

    def rerun_history_item(self, session_id: str, *, resume: bool = False) -> dict[str, Any]:
        detail = self.history.get_session(session_id)
        if detail is None:
            raise ValueError(f"未找到历史会话 {session_id}")
        title = str(detail.get("title") or "").strip()
        if not title:
            raise ValueError("该历史记录没有可执行的任务内容。")
        mode = str(detail.get("mode") or "drive")
        if resume:
            steps = [str(s.get("text") or "").strip() for s in (detail.get("steps") or []) if str(s.get("text") or "").strip()][-6:]
            steps_line = f"\n上次已执行步骤：{' -> '.join(steps)}" if steps else ""
            summary_line = f"\n上次结果摘要：{str(detail.get('summary') or '')[:300]}" if detail.get("summary") else ""
            prompt = (
                f"继续此前会话（{session_id}）的任务：{title}{steps_line}{summary_line}\n"
                "请观察当前状态并继续完成剩余目标，不要重复已经生效的步骤。"
            )
            return self.start_task(prompt, mode=mode)
        return self.start_task(title, mode=mode)

    def clear_history(self, scope: str = "all") -> dict[str, Any]:
        res = self.history.clear(scope=scope)
        if res.get("scope") != "cache_only":
            with self.lock:
                self.recent.clear()
                self.session_context.clear()
                self.last_interrupted = None
                self.answer = ""
                self.answer_is_error = False
        self.broadcast()
        return {
            "ok": True,
            "scope": res.get("scope", "all"),
            "removed_files": res.get("removed_files", 0),
            "freed_bytes": res.get("freed_bytes", 0),
            "freed_label": res.get("freed_label", "0 B"),
            "disk": self._history_disk_stats(),
            "state": self.snapshot(),
        }

    def reset_session(self) -> dict[str, Any]:
        with self.lock:
            self.session_context.clear()
            self.last_interrupted = None
            self.answer = ""
            self.answer_is_error = False
        self.broadcast()
        return self.snapshot()

    def _ensure_mcp_token(self) -> str:
        import secrets

        settings = load_settings()
        tok = str(settings.get("mcp_token") or "").strip()
        if len(tok) < 32:
            tok = secrets.token_hex(20)
            save_settings({"mcp_token": tok})
        return tok

    @staticmethod
    def _detect_lan_ips() -> list[str]:
        import socket

        ips: list[str] = []
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 80))
                primary = s.getsockname()[0]
                if primary and not primary.startswith("127."):
                    ips.append(primary)
        except OSError:
            pass
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = str(info[4][0])
                if ip and not ip.startswith(("127.", "169.254.")) and ip not in ips:
                    ips.append(ip)
        except OSError:
            pass
        return ips

    def mcp_status(self) -> dict[str, Any]:
        import importlib.util
        import socket

        settings = load_settings()
        port = int(settings.get("mcp_http_port") or 8767)
        lan_share = bool(settings.get("mcp_lan_share", False))
        lan_ips = self._detect_lan_ips()
        bind_host = "0.0.0.0" if lan_share else "127.0.0.1"
        tok = self._ensure_mcp_token()
        src_dir = str(Path(__file__).resolve().parents[1])
        bin_dir = Path(sys.executable).parent
        cli_bin = bin_dir / ("mydive.exe" if sys.platform == "win32" else "mydive")
        running = False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.35):
                running = True
        except OSError:
            pass
        with self.lock:
            managed = self._mcp_proc is not None and self._mcp_proc.poll() is None
        mode = str(settings.get("mcp_mode") or "tools").strip().lower()
        if mode not in ("tools", "agent"):
            mode = "tools"
        tools_list = (
            [
                {"name": "mydive_execute", "desc": "接收自然语言任务，由 MyDive 自主执行并返回结果"},
                {"name": "mydive_wait", "desc": "继续等待长任务完成（避免 60s MCP 超时，不中断任务）"},
                {"name": "mydive_observe", "desc": "250ms 轻量截屏与前台控件状态（不调 LLM）"},
                {"name": "mydive_search_files", "desc": "调用本机 Spotlight / Everything 快速检索应用与文件"},
                {"name": "mydive_stop", "desc": "紧急中止正在运行的任务"},
                {"name": "mydive_reset_session", "desc": "清空当前多轮会话上下文"},
            ]
            if mode == "agent"
            else [
                {"name": "mydive_observe", "desc": "获取当前屏幕截图、控件树与运行状态"},
                {"name": "mydive_act", "desc": "直接执行键鼠/控件/应用唤起指令行"},
                {"name": "mydive_point", "desc": "单步精准指针定位与点击"},
                {"name": "mydive_decide", "desc": "调用本地 Laya 或配置好的决策模型评估状态"},
                {"name": "mydive_set_mode", "desc": "切换 guide / background / drive 模式"},
                {"name": "mydive_stop", "desc": "紧急中止正在运行的任务"},
            ]
        )
        lan_url = f"http://{lan_ips[0]}:{port}/mcp" if lan_ips else ""
        return {
            "mcp_installed": importlib.util.find_spec("mcp") is not None,
            "running": running,
            "managed": managed,
            "mode": mode,
            "http_url": f"http://127.0.0.1:{port}/mcp",
            "bind_host": bind_host,
            "lan_share": lan_share,
            "lan_ips": lan_ips,
            "lan_url": lan_url,
            "port": port,
            "token": tok,
            "no_auth": bool(settings.get("mcp_no_auth", False)),
            "python": sys.executable,
            "pythonpath": src_dir,
            "cli_path": str(cli_bin) if cli_bin.is_file() else f"{sys.executable} -m mydive.cli",
            "tools": tools_list,
        }

    def start_mcp_http(self, *, persist: bool = True) -> dict[str, Any]:
        with self._mcp_lock:
            res = self._start_mcp_http_locked()
            if persist and res.get("running") and not res.get("error"):
                save_settings({"mcp_http_autostart": True})
            return res

    def _start_mcp_http_locked(self) -> dict[str, Any]:
        import subprocess
        import socket

        with self.lock:
            if self._mcp_proc is not None and self._mcp_proc.poll() is None:
                return self.mcp_status()
        settings = load_settings()
        port = int(settings.get("mcp_http_port") or 8767)
        bind_host = "0.0.0.0" if settings.get("mcp_lan_share", False) else "127.0.0.1"
        mode = str(settings.get("mcp_mode") or "tools").strip().lower()
        tok = self._ensure_mcp_token()
        env = dict(os.environ)
        env["MYDIVE_MCP_TOKEN"] = tok
        env["MYDIVE_MCP_MODE"] = mode
        env["MYDIVE_PARENT_PID"] = str(os.getpid())
        bundled = os.environ.get("MYDIVE_BUNDLED") == "1"
        if bundled:
            for k in list(env):
                if k.upper().startswith(("PYTHON", "VIRTUAL_ENV")):
                    env.pop(k, None)
            cmd = [sys.executable, "-I", "-B", "-X", "utf8", "-m", "mydive.cli", "mcp", "--mode", mode, "--http", f"{bind_host}:{port}"]
        else:
            src_dir = str(Path(__file__).resolve().parents[1])
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_dir
            cmd = [sys.executable, "-m", "mydive.cli", "mcp", "--mode", mode, "--http", f"{bind_host}:{port}"]
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **self._win_no_window(),
        )
        with self.lock:
            self._mcp_proc = proc
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                with self.lock:
                    if self._mcp_proc is proc:
                        self._mcp_proc = None
                return {**self.mcp_status(), "error": f"HTTP MCP 进程已退出（{proc.returncode}）"}
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return self.mcp_status()
            except OSError:
                time.sleep(0.05)
        return {**self.mcp_status(), "error": "HTTP MCP 启动超时，端口未监听"}

    def stop_mcp_http(self, *, persist: bool = False) -> dict[str, Any]:
        with self._mcp_lock:
            if persist:
                save_settings({"mcp_http_autostart": False})
            with self.lock:
                proc = self._mcp_proc
                self._mcp_proc = None
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
            return self.mcp_status()

    def regen_mcp_token(self) -> dict[str, Any]:
        import secrets

        tok = secrets.token_hex(20)
        save_settings({"mcp_token": tok})
        was_managed = False
        with self.lock:
            was_managed = self._mcp_proc is not None and self._mcp_proc.poll() is None
        if was_managed:
            self.stop_mcp_http(persist=False)
            return self.start_mcp_http()
        return self.mcp_status()

    @staticmethod
    def _mac_frontmost_bundle() -> str:
        """Query the real-time macOS frontmost app bundle ID (NSWorkspace caches on headless threads)."""
        import subprocess

        try:
            front = subprocess.run(
                ["lsappinfo", "front"], capture_output=True, text=True, timeout=1.5
            )
            asn = (front.stdout or "").strip()
            if not asn:
                return ""
            info = subprocess.run(
                ["lsappinfo", "info", "-only", "bundleid", "-app", asn],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            m = re.search(r'"CFBundleIdentifier"\s*=\s*"([^"]+)"', info.stdout or "")
            return m.group(1).strip() if m else ""
        except Exception:
            return ""

    @staticmethod
    def _win_process_basename(pid: int) -> str:
        """Return lower-cased executable basename (e.g. 'mydive.exe', 'msedge.exe') for a Win32 PID."""
        if pid <= 0:
            return ""
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.windll.kernel32
            h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(len(buf))
                if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return os.path.basename(buf.value).lower()
            finally:
                kernel32.CloseHandle(h)
        except Exception:
            pass
        return ""

    @classmethod
    def _win_is_own_window(cls, hwnd: int, pid: int) -> bool:
        """Return True only if a Win32 window actually belongs to MyDive (never match browser tabs by title prefix)."""
        if pid <= 0 or pid == os.getpid() or pid == os.getppid():
            return True
        exe = cls._win_process_basename(pid)
        if exe == "mydive.exe":
            return True
        # Unpacked Electron dev mode runs as electron.exe with exact MyDive window titles.
        if exe == "electron.exe":
            try:
                import win32gui

                title = (win32gui.GetWindowText(hwnd) or "").strip()
                if title in ("MyDive", "MyDive 控制台", "欢迎使用 MyDive"):
                    return True
            except Exception:
                pass
        return False

    @classmethod
    def _capture_caller_focus(cls) -> dict[str, Any] | None:
        """Record the active foreground app before a delegated MCP task or confirm dialog switches windows."""
        try:
            if sys.platform == "darwin":
                bid = cls._mac_frontmost_bundle()
                if not bid or bid in ("ai.mydive.app", "com.mydive.desktop"):
                    return None
                return {"bundle": bid}
            if sys.platform == "win32":
                import win32gui
                import win32process

                hwnd = win32gui.GetForegroundWindow()
                if not hwnd:
                    return None
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if cls._win_is_own_window(int(hwnd), int(pid)):
                    return None
                return {"pid": int(pid), "hwnd": int(hwnd)}
        except Exception:
            return None
        return None

    @classmethod
    def _restore_caller_focus(cls, caller: dict[str, Any] | None) -> bool:
        """Bring the saved target/caller app back to the foreground after MyDive took focus."""
        if not caller:
            return False
        try:
            if sys.platform == "darwin":
                import subprocess

                bid = str(caller.get("bundle") or "").strip()
                if not bid:
                    return False
                if cls._mac_frontmost_bundle() == bid:
                    return True
                res = subprocess.run(["open", "-b", bid], capture_output=True, timeout=2.5)
                if res.returncode != 0:
                    return False
                for _ in range(10):
                    if cls._mac_frontmost_bundle() == bid:
                        return True
                    time.sleep(0.03)
                return True
            elif sys.platform == "win32":
                import ctypes
                import win32con
                import win32gui
                import win32process

                hwnd = int(caller.get("hwnd") or 0)
                if not hwnd or not win32gui.IsWindow(hwnd):
                    return False
                cur_hwnd = win32gui.GetForegroundWindow()
                if cur_hwnd == hwnd:
                    return True
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                user32 = ctypes.windll.user32
                my_tid = int(ctypes.windll.kernel32.GetCurrentThreadId())
                fg_tid = int(win32process.GetWindowThreadProcessId(cur_hwnd)[0]) if cur_hwnd else 0
                tgt_tid = int(win32process.GetWindowThreadProcessId(hwnd)[0])
                attached: list[tuple[int, int]] = []
                try:
                    # Attach *this* calling thread to both the current foreground thread (e.g. MyDive.exe)
                    # and the target window's thread (e.g. msedge.exe) so SetForegroundWindow bypasses
                    # Windows' Foreground Lock Timeout reliably without sending Alt (which focuses menu bars).
                    for other_tid in (fg_tid, tgt_tid):
                        if other_tid and other_tid != my_tid and (my_tid, other_tid) not in attached:
                            if user32.AttachThreadInput(my_tid, other_tid, True):
                                attached.append((my_tid, other_tid))
                    try:
                        win32gui.BringWindowToTop(hwnd)
                        user32.SetActiveWindow(hwnd)
                    except Exception:
                        pass
                    try:
                        win32gui.SetForegroundWindow(hwnd)
                    except Exception:
                        pass
                    for _ in range(10):
                        if win32gui.GetForegroundWindow() == hwnd:
                            return True
                        time.sleep(0.02)
                    # Neutral key fallback (VK_F22=0x85, never triggers browser Alt menu bar / input blur).
                    try:
                        user32.keybd_event(0x85, 0, 0, 0)
                        user32.keybd_event(0x85, 0, 2, 0)
                        win32gui.BringWindowToTop(hwnd)
                        win32gui.SetForegroundWindow(hwnd)
                    except Exception:
                        pass
                    for _ in range(10):
                        if win32gui.GetForegroundWindow() == hwnd:
                            return True
                        time.sleep(0.02)
                    return win32gui.GetForegroundWindow() == hwnd
                finally:
                    for a, b in reversed(attached):
                        try:
                            user32.AttachThreadInput(a, b, False)
                        except Exception:
                            pass
        except Exception:
            return False
        return False

    def mcp_rpc(self, op: str, args: dict[str, Any]) -> Any:
        import base64

        settings = load_settings()
        if op == "search_files":
            return self.quick_index.search(
                str(args.get("query") or ""),
                kind=str(args.get("kind") or "all"),
                limit=int(args.get("limit") or 15),
            )
        if op == "observe":
            import io
            import subprocess
            from PIL import Image
            from .capture.backends import adaptive_max_edge, downscale, make_backend
            from .capture.displays import pick_display

            disp_idx = int(args.get("display") or settings.get("display") or 1)
            display = pick_display(disp_idx)
            spd = float(settings.get("speed") if settings.get("speed") is not None else 0.5)
            obs_edge, obs_q = adaptive_max_edge(display, spd)
            img = None
            exclude = [] if (sys.platform != "darwin" or settings.get("let_model_see")) else ["ai.mydive.app"]
            for pref in ("auto", "mss"):
                try:
                    backend = make_backend(pref, exclude if pref == "auto" else None)
                    try:
                        img = backend.grab(display, obs_edge)
                    finally:
                        close = getattr(backend, "close", None)
                        if callable(close):
                            close()
                    if img is not None:
                        break
                except Exception:
                    continue
            if img is None:
                raise RuntimeError("屏幕截图失败，请检查系统屏幕录制权限后重试")
            w, h = img.size
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=obs_q)
            jpeg_bytes = buf.getvalue()
            elements: list[str] = []
            if sys.platform in ("darwin", "win32"):
                try:
                    if sys.platform == "win32":
                        from .act.uia import scan_front_elements
                    else:
                        from .act.ax import scan_front_elements
                    from .elements import parse_table

                    els = scan_front_elements(display, w, h, limit=60, budget_s=0.35)
                    if els:
                        table = parse_table(
                            {"table": "ax-obs", "frame_seq": 1, "frame": [w, h], "elements": els}
                        )
                        elements = table.lines("pixels", limit=60)
                except Exception:
                    pass
            with self.lock:
                tasks = ([deepcopy(self.current)] if self.current else []) + deepcopy(self.recent[:5])
                label = self.status
            from .local_vision import frontmost_window_info, ocr_region_norm1000
            from .types import Frame as _ObsFrame

            obs_frame = _ObsFrame(jpeg=jpeg_bytes, width=w, height=h, t=0.0, seq=1, display=display)
            win_info = frontmost_window_info(obs_frame)
            ocr_lines: list[str] = []
            if bool(args.get("include_ocr")):
                try:
                    ocr_lines, _, _ = ocr_region_norm1000(obs_frame, None, frontmost_only=True, limit=120, space="pixels")
                except Exception:
                    ocr_lines = []
            out_obs: dict[str, Any] = {
                "seq": int(time.time()),
                "label": label,
                "mode": settings.get("mode", "guide"),
                "drive_consent": bool(settings.get("drive_consent", False)),
                "display": disp_idx,
                "coordinate_space": "pixels",
                "width": w,
                "height": h,
                "frontmost_app": (win_info or {}).get("owner") or "",
                "frontmost_window_bounds": list(win_info["bounds_px"]) if win_info else None,
                "elements": elements,
                "tasks": tasks,
                "jpeg": base64.b64encode(jpeg_bytes).decode("ascii"),
            }
            if ocr_lines:
                out_obs["ocr"] = ocr_lines
            return out_obs

        if op == "execute_task":
            text = str(args.get("text") or "").strip()
            mode = args.get("mode") or settings.get("mode") or "drive"
            raw_to = int(args.get("timeout_s") or 0)
            timeout_s = max(10, min(3600, raw_to)) if raw_to > 0 else 0
            poll_window_s = max(10, min(55, int(args.get("poll_window_s") or 46)))
            include_shot = bool(args.get("include_screenshot", False))
            replace = bool(args.get("replace", False))
            return_focus = bool(args.get("return_focus", True))
            disp_idx = int(args.get("display") or settings.get("display") or 1)
            caller_focus = self._capture_caller_focus() if return_focus else None
            if replace:
                with self.lock:
                    prev_workers = [
                        c["worker"]
                        for tid, c in self._controls.items()
                        if c.get("worker") is not None and (str(mode) != "drive" or self.active_tasks.get(tid, {}).get("mode") == "drive")
                    ]
                self.stop_task()
                for pw in prev_workers:
                    pw.join(timeout=2.5)
            # Capture this task’s result, not a later request’s global answer.
            result = queue.Queue(maxsize=1)
            with self.lock:
                task = self.start_task(text, mode=str(mode), display=disp_idx,
                                       delegated=True, reply=result,
                                       timeout_s=(timeout_s if timeout_s > 0 else None))
                tid = task["id"]
                self._mcp_waiters[tid] = (result, caller_focus, text)
                if len(self._mcp_waiters) > 16:
                    for old_k in list(self._mcp_waiters.keys())[:-16]:
                        self._mcp_waiters.pop(old_k, None)
                worker = (self._controls.get(tid) or {}).get("worker")
            wait_cap = timeout_s if timeout_s > 0 else poll_window_s
            timed_out = False
            still_running = False
            try:
                summary, failed, turns = result.get(timeout=wait_cap)
            except queue.Empty:
                if timeout_s <= 0:
                    # Goal-driven mode: stay safely under the MCP host's 60s tool timeout
                    # WITHOUT killing the running task — let the host continue via mydive_wait(task_id).
                    still_running = True
                    with self.lock:
                        live_task = self.active_tasks.get(tid) or next((r for r in self.recent if r["id"] == tid), task)
                        live_notes = list((live_task or {}).get("notes") or [])
                        raw_steps = [s["text"] for s in (live_task or {}).get("steps", []) if s.get("text")]
                        turns = len(self.session_context)
                    clean_steps = [s for s in raw_steps if not s.startswith(("turn ", "gate:", "interrupted:", "posted:"))][-12:]
                    return {
                        "task_id": tid,
                        "mode": task["mode"],
                        "status": "in_progress",
                        "ok": True,
                        "running": True,
                        "summary": f"任务仍在自主执行中（已耗时约 {wait_cap}s，已记录 {len(live_notes)} 项要点），请调用 mydive_wait(task_id=\"{tid}\") 继续等待直至目标完成。",
                        "notes": live_notes,
                        "steps": clean_steps,
                        "session_turns": turns,
                        "next_action": f"Call mydive_wait(task_id='{tid}') to continue waiting until the task finishes.",
                    }
                timed_out = True
                with self.lock:
                    worker = (self._controls.get(tid) or {}).get("worker") or worker
                    partial_notes = list((self.active_tasks.get(tid) or {}).get("notes") or [])
                    self.stop_task(tid)
                    self._mcp_waiters.pop(tid, None)
                    if partial_notes:
                        lines = [f"- {k}：{v}" for k, v in partial_notes]
                        summary = f"接近超时（{timeout_s}s）已收口，已采集的要点如下：\n" + "\n".join(lines)
                        failed = False
                    else:
                        summary, failed = "", True
                    turns = len(self.session_context)
                if worker is not None:
                    worker.join(timeout=3)
            else:
                with self.lock:
                    self._mcp_waiters.pop(tid, None)
                if task["route"] != "realtime" and worker is not None:
                    worker.join(timeout=1)
            with self.lock:
                done_task = next((r for r in self.recent if r["id"] == tid), None)
            raw_steps = [s["text"] for s in (done_task or {}).get("steps", []) if s.get("text")]
            clean_steps = [
                s
                for s in raw_steps
                if not s.startswith(("turn ", "gate:", "interrupted:", "posted:"))
            ][-12:]
            state = done_task["state"] if done_task else "done"
            if timed_out:
                if not failed and summary:
                    status = "partial"
                    ok = True
                else:
                    status = "timeout"
                    ok = False
                    summary = f"执行超时（{timeout_s}s）已自动停止；已完成 {len(clean_steps)} 步，可调用 mydive_observe 核对当前屏幕状态。"
            elif state == "stopped":
                status = "stopped"
                ok = False
                summary = summary or "任务已停止（未完成）。"
            elif state in ("asked", "max_turns", "unverified"):
                status = state
                ok = False
            elif "达到单轮上限" in (summary or ""):
                status = "max_turns"
                ok = False
            else:
                status = state
                ok = not failed
                summary = summary or "任务已执行完成。"
            out: dict[str, Any] = {
                "task_id": tid,
                "session_id": tid,
                "mode": task["mode"],
                "status": status,
                "ok": ok,
                "summary": summary,
                "steps": clean_steps,
                "session_turns": turns,
            }
            if done_task and done_task.get("notes"):
                out["notes"] = list(done_task["notes"])
            if done_task and done_task.get("ocr_ledger"):
                out["ocr_ledger"] = str(done_task["ocr_ledger"])
                out["captured_screens"] = int(done_task.get("ledger_screens") or 0)
            if task.get("intent"):
                out["intent"] = task["intent"]
            if include_shot:
                try:
                    obs = self.mcp_rpc("observe", {})
                    out["jpeg"] = obs.get("jpeg")
                except Exception:
                    pass
            # Restore caller window (e.g. DSH) after the task finishes unless this was
            # a pure one-shot app-launch fastpath (e.g. "打开微信").
            pure_launch = task.get("route") == "instant" and bool(
                re.fullmatch(r"(打开|启动|切换到?|open|launch)\s+[\w\u4e00-\u9fff ._-]+", text, re.I)
            )
            if return_focus and caller_focus and not pure_launch and not still_running:
                out["focus_restored"] = self._restore_caller_focus(caller_focus)
            return out

        if op == "wait_task":
            tid = str(args.get("task_id") or "").strip()
            poll_window_s = max(5, min(55, int(args.get("poll_window_s") or 46)))
            include_shot = bool(args.get("include_screenshot", False))
            return_focus = bool(args.get("return_focus", True))
            with self.lock:
                if not tid:
                    tid = next(iter(self.active_tasks.keys()), "") or (self.recent[0]["id"] if self.recent else "")
                waiter_entry = self._mcp_waiters.get(tid)
                done_task = next((r for r in self.recent if r["id"] == tid), None)
                active_task = self.active_tasks.get(tid)
                turns = len(self.session_context)
            if not tid or (done_task is None and active_task is None and waiter_entry is None):
                return {"ok": False, "status": "not_found", "error": f"未找到任务 {tid!r}。"}

            caller_focus = waiter_entry[1] if waiter_entry else None
            summary = ""
            failed = False
            if done_task is not None and active_task is None:
                summary = str(done_task.get("final_summary") or self.answer or "")
                failed = bool(done_task.get("failed", done_task.get("state") in ("stopped", "error")))
                with self.lock:
                    self._mcp_waiters.pop(tid, None)
            elif waiter_entry is not None:
                q_wait = waiter_entry[0]
                try:
                    summary, failed, turns = q_wait.get(timeout=poll_window_s)
                except queue.Empty:
                    with self.lock:
                        live_task = self.active_tasks.get(tid) or next((r for r in self.recent if r["id"] == tid), None)
                        live_notes = list((live_task or {}).get("notes") or [])
                        raw_steps = [s["text"] for s in (live_task or {}).get("steps", []) if s.get("text")]
                        is_still_active = tid in self.active_tasks
                        turns = len(self.session_context)
                    if is_still_active:
                        clean_steps = [s for s in raw_steps if not s.startswith(("turn ", "gate:", "interrupted:", "posted:"))][-12:]
                        return {
                            "task_id": tid,
                            "session_id": tid,
                            "status": "in_progress",
                            "ok": True,
                            "running": True,
                            "summary": f"任务仍在执行中（已记录 {len(live_notes)} 项要点），请继续调用 mydive_wait(task_id=\"{tid}\")。",
                            "notes": live_notes,
                            "steps": clean_steps,
                            "session_turns": turns,
                            "next_action": f"Call mydive_wait(task_id='{tid}') to continue waiting.",
                        }
                    done_task = live_task
                    summary = str((done_task or {}).get("final_summary") or self.answer or "")
                    failed = bool((done_task or {}).get("failed", False))
                with self.lock:
                    self._mcp_waiters.pop(tid, None)
                    done_task = next((r for r in self.recent if r["id"] == tid), done_task)
            else:
                # Fallback poll when no reply queue was stored
                deadline = time.time() + poll_window_s
                while time.time() < deadline:
                    with self.lock:
                        if tid not in self.active_tasks:
                            done_task = next((r for r in self.recent if r["id"] == tid), None)
                            break
                    time.sleep(0.4)
                with self.lock:
                    if tid in self.active_tasks:
                        live_task = self.active_tasks[tid]
                        live_notes = list(live_task.get("notes") or [])
                        raw_steps = [s["text"] for s in live_task.get("steps", []) if s.get("text")]
                        clean_steps = [s for s in raw_steps if not s.startswith(("turn ", "gate:", "interrupted:", "posted:"))][-12:]
                        return {
                            "task_id": tid,
                            "session_id": tid,
                            "status": "in_progress",
                            "ok": True,
                            "running": True,
                            "summary": f"任务仍在执行中（已记录 {len(live_notes)} 项要点），请继续调用 mydive_wait(task_id=\"{tid}\")。",
                            "notes": live_notes,
                            "steps": clean_steps,
                            "session_turns": len(self.session_context),
                            "next_action": f"Call mydive_wait(task_id='{tid}') to continue waiting.",
                        }
                summary = str((done_task or {}).get("final_summary") or self.answer or "")
                failed = bool((done_task or {}).get("failed", False))

            raw_steps = [s["text"] for s in (done_task or {}).get("steps", []) if s.get("text")]
            clean_steps = [s for s in raw_steps if not s.startswith(("turn ", "gate:", "interrupted:", "posted:"))][-12:]
            state = (done_task or {}).get("state") or ("error" if failed else "done")
            ok = not failed and state not in ("stopped", "error", "asked", "unverified")
            out = {
                "task_id": tid,
                "mode": (done_task or {}).get("mode", "drive"),
                "status": state,
                "ok": ok,
                "summary": summary or ("任务已停止（未完成）。" if state == "stopped" else "任务已执行完成。"),
                "steps": clean_steps,
                "session_turns": turns,
            }
            if done_task and done_task.get("notes"):
                out["notes"] = list(done_task["notes"])
            if done_task and done_task.get("ocr_ledger"):
                out["ocr_ledger"] = str(done_task["ocr_ledger"])
                out["captured_screens"] = int(done_task.get("ledger_screens") or 0)
            if include_shot:
                try:
                    obs = self.mcp_rpc("observe", {})
                    out["jpeg"] = obs.get("jpeg")
                except Exception:
                    pass
            if return_focus and caller_focus:
                out["focus_restored"] = self._restore_caller_focus(caller_focus)
            return out

        if op == "reset_session":
            self.reset_session()
            return {"ok": True, "session_turns": 0}

        if op == "run_task":
            text = str(args.get("text") or "").strip()
            mode = args.get("mode") or settings.get("mode") or "guide"
            task = self.start_task(text, mode=str(mode), delegated=True)
            return {"task_id": task["id"], "mode": task["mode"], "status": task["state"]}

        if op == "task_status":
            tid = str(args.get("id") or "").strip()
            with self.lock:
                if tid and tid in self.active_tasks:
                    return {"found": True, "task": deepcopy(self.active_tasks[tid]), "status": "working", "answer": ""}
                for q_task, _, _, _ in self.queued_tasks:
                    if tid and q_task["id"] == tid:
                        return {"found": True, "task": deepcopy(q_task), "status": "queued", "answer": ""}
                if self.current and (not tid or self.current["id"] == tid):
                    return {"found": True, "task": deepcopy(self.current), "status": self.status, "answer": self.answer}
                for r in self.recent:
                    if r["id"] == tid:
                        return {"found": True, "task": deepcopy(r), "status": r["state"], "answer": self.answer}
            return {"found": False, "id": tid}

        if op == "tasks":
            with self.lock:
                out = (
                    [deepcopy(t) for t in self.active_tasks.values()]
                    + [deepcopy(q[0]) for q in self.queued_tasks]
                    + deepcopy(self.recent[:10])
                )
            return out

        if op == "stop":
            self.stop_task(str(args.get("id") or "").strip() or None)
            return {"stopped": True}

        if op == "set_mode":
            mode = str(args.get("mode") or "guide")
            if mode == "dry-run":
                mode = "guide"
            self.update_settings({"mode": mode})
            return {"mode": load_settings().get("mode")}

        if op == "act":
            lines = args.get("lines") or []
            if not isinstance(lines, list) or not lines:
                return []
            live = settings.get("mode") in LIVE_MODES and settings.get("drive_consent") is True
            if live:
                with self.lock:
                    if any(t["mode"] == "drive" for t in self.active_tasks.values()):
                        raise ValueError("已有接管模式任务正在操控键鼠，请等待完成或先停止。")
            _preflight(live)
            from .act.backend import make_input_backend
            from .act.executor import Executor
            from .capture.backends import adaptive_max_edge, fit_size, make_backend
            from .capture.displays import pick_display
            from .clock import SessionClock
            from .commands import GRID, NORM1000, Command, grid_to_frame, parse_line
            from .desktop_engine import is_quit_shortcut
            from .local_vision import find_text_target, frontmost_window_info
            from .types import Frame

            disp_idx = int(args.get("display") or settings.get("display") or 1)
            space_arg = str(args.get("space") or "pixels").strip().lower()
            use_norm = space_arg == NORM1000
            display = pick_display(disp_idx)
            spd = float(settings.get("speed") if settings.get("speed") is not None else 0.5)
            obs_edge, _ = adaptive_max_edge(display, spd)
            w, h = fit_size(int(display.width_pt * display.scale), int(display.height_pt * display.scale), obs_edge)
            frame = Frame(seq=1, t=0.0, width=w, height=h, jpeg=b"", display=display)
            use_virtual_cursor = True

            def _capture_live_frame() -> Frame:
                import io

                exclude = [] if (sys.platform != "darwin" or settings.get("let_model_see")) else ["ai.mydive.app"]
                for pref in ("auto", "mss"):
                    try:
                        bk = make_backend(pref, exclude if pref == "auto" else None)
                        try:
                            im = bk.grab(display, obs_edge)
                        finally:
                            cl = getattr(bk, "close", None)
                            if callable(cl):
                                cl()
                        if im is not None:
                            buf = io.BytesIO()
                            im.convert("RGB").save(buf, format="JPEG", quality=88)
                            return Frame(seq=1, t=0.0, width=im.size[0], height=im.size[1], jpeg=buf.getvalue(), display=display)
                    except Exception:
                        continue
                return frame

            def on_act_pointer(px: float, py: float, action: str, label: str = "") -> None:
                with self.lock:
                    seq = int(self.agent_cursor.get("seq", 0)) + 1
                    self.agent_cursor = {
                        "visible": action != "hide",
                        "x": round(float(px), 1),
                        "y": round(float(py), 1),
                        "action": action,
                        "label": label,
                        "seq": seq,
                        "ts": time.time(),
                    }
                self.broadcast()

            exec_backend = make_input_backend(live, virtual_cursor=use_virtual_cursor)
            executor = Executor(
                exec_backend,
                SessionClock(),
                live=live,
                virtual_cursor=use_virtual_cursor,
                pointer_speed=str(settings.get("pointer_speed") or "normal"),
                pointer_callback=on_act_pointer if use_virtual_cursor else None,
            )

            async def _run_lines() -> list[str]:
                out_lines: list[str] = []
                cur_frame = frame
                for raw in lines:
                    if use_norm:
                        cmd = parse_line(str(raw), width=GRID + 1, height=GRID + 1)
                        if isinstance(cmd, Command):
                            cmd = grid_to_frame(cmd, cur_frame.width, cur_frame.height)
                    else:
                        cmd = parse_line(str(raw), width=cur_frame.width, height=cur_frame.height)
                    if not isinstance(cmd, Command):
                        out_lines.append(f"rejected: {raw}")
                        continue
                    if is_quit_shortcut(cmd, ""):
                        out_lines.append(f"blocked: unauthorized quit shortcut ({cmd.raw})")
                        break
                    if cmd.verb == "click_text":
                        if not cur_frame.jpeg:
                            cur_frame = _capture_live_frame()
                        found = find_text_target(cur_frame, str(cmd.args.get("text") or ""), space="pixels")
                        if not found.get("ok"):
                            cands = ", ".join(list(found.get("candidates") or [])[:6])
                            out_lines.append(f"not_found: {raw}" + (f" (visible: {cands})" if cands else ""))
                            break
                        tx, ty = int(found["x_px"]), int(found["y_px"])
                        cnt = int(cmd.args.get("count") or 1)
                        btn = str(cmd.args.get("button") or "left")
                        raw_desc = f'click {tx} {ty}  # "{found.get("matched")}"'
                        cmd = (
                            Command("double", {"x": tx, "y": ty}, raw_desc, cmd.index)
                            if cnt == 2 and btn == "left"
                            else Command("click", {"x": tx, "y": ty, "button": btn, "count": cnt}, raw_desc, cmd.index)
                        )
                    elif cmd.verb == "scroll":
                        winfo = frontmost_window_info(cur_frame)
                        if winfo is not None:
                            wx1, wy1, wx2, wy2 = winfo["bounds_px"]
                            ww, wh = max(1, wx2 - wx1), max(1, wy2 - wy1)
                            sx, sy = int(cmd.args["x"]), int(cmd.args["y"])
                            mx, my = min(40, max(12, ww // 12)), min(48, max(16, wh // 12))
                            if sx < wx1 + 6 or sx > wx2 - 6 or sy < wy1 + 6 or sy > wy2 - 6:
                                cmd.args["x"] = max(wx1 + mx, min(wx2 - mx, sx))
                                cmd.args["y"] = max(wy1 + my, min(wy2 - my, sy))
                    res = await executor.execute(cmd, cur_frame)
                    out_lines.append(f"error: {res.error}" if res.error else f"ok: {cmd.raw}")
                    if res.error:
                        break
                return out_lines

            from contextlib import nullcontext
            from .safety.acting import acting

            with acting() if live else nullcontext():
                try:
                    return asyncio.run(_run_lines())
                finally:
                    executor.release_all()
                    if use_virtual_cursor and live:
                        def _hide_later() -> None:
                            time.sleep(0.45)
                            with self.lock:
                                if not self.active_tasks and time.time() - float(self.agent_cursor.get("ts") or 0) >= 0.4:
                                    seq = int(self.agent_cursor.get("seq", 0)) + 1
                                    self.agent_cursor = {
                                        "visible": False,
                                        "x": float(self.agent_cursor.get("x") or 0.0),
                                        "y": float(self.agent_cursor.get("y") or 0.0),
                                        "action": "hide",
                                        "label": "",
                                        "seq": seq,
                                        "ts": time.time(),
                                    }
                                    self.broadcast()
                        threading.Thread(target=_hide_later, daemon=True).start()

        if op == "decide":
            from .decide.base import Question

            raw_qs = args.get("questions") or []
            qs = [
                Question(
                    name=str(q.get("name") or f"q{i}"),
                    kind=str(q.get("kind") or "predicate"),
                    instructions=str(q.get("instructions") or ""),
                    options=q.get("options"),
                    levels=q.get("levels"),
                )
                for i, q in enumerate(raw_qs)
                if isinstance(q, dict)
            ]
            cfg = load_config(overrides={"decider": "local"})
            decider = self._build_decider(settings, None, cfg)
            answers = asyncio.run(decider.decide(qs, text=str(args.get("text") or "")))
            return [asdict(a) for a in answers]

        raise ValueError(f"unknown mcp op: {op}")

    def stop_laya_server(self) -> dict[str, Any]:
        with self.lock:
            proc = self._laya_proc
            self._laya_proc = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        return self.laya_status()

    def uninstall_laya(self) -> dict[str, Any]:
        import shutil

        self.stop_laya_server()
        venv_dir, _, _ = _laya_venv_paths()
        try:
            shutil.rmtree(venv_dir, ignore_errors=True)
        except Exception as exc:
            raise RuntimeError(f"卸载 Laya 失败：{exc}") from exc
        with self.lock:
            self.laya_install = {"status": "idle", "note": "", "error": ""}
        return self.laya_status()

    def _publish_agent_cursor(self, px: float, py: float, action: str, label: str = "") -> None:
        with self.lock:
            seq = int(self.agent_cursor.get("seq", 0)) + 1
            self.agent_cursor = {
                "visible": action != "hide",
                "x": round(float(px), 1),
                "y": round(float(py), 1),
                "action": action,
                "label": label,
                "seq": seq,
                "ts": time.time(),
            }
        self.broadcast()

    def _hide_agent_cursor(self, *, broadcast: bool = True) -> None:
        with self.lock:
            seq = int(self.agent_cursor.get("seq", 0)) + 1
            self.agent_cursor = {
                "visible": False,
                "x": float(self.agent_cursor.get("x") or 0.0),
                "y": float(self.agent_cursor.get("y") or 0.0),
                "action": "hide",
                "label": "",
                "seq": seq,
                "ts": time.time(),
            }
        if broadcast:
            self.broadcast()

    def _sync_primary_locked(self) -> None:
        if self.active_tasks:
            drive_first = next((t for t in self.active_tasks.values() if t["mode"] == "drive"), None)
            self.current = drive_first or next(iter(self.active_tasks.values()))
            if self.pending_confirm is not None:
                self.status = "confirm"
            elif any(t.get("steps") for t in self.active_tasks.values()):
                self.status = "working"
            else:
                self.status = "thinking"
            n_act = len(self.active_tasks)
            n_q = len(self.queued_tasks)
            if n_act > 1 or n_q > 0:
                parts = [f"{n_act} 个任务并发执行中"]
                if n_q:
                    parts.append(f"{n_q} 个排队")
                self.status_note = " · ".join(parts)
            else:
                last_step = (self.current["steps"][-1]["text"] if self.current.get("steps") else self.current["title"])
                self.status_note = last_step[:120]
        else:
            self.current = None

    def _launch_task_locked(self, task: dict[str, Any], spec: str, settings: dict[str, Any], reply: Any = None) -> None:
        tid = task["id"]
        task["state"] = "active"
        ctrl: dict[str, Any] = {
            "cancel": threading.Event(),
            "killswitch": None,
            "brain_task": None,
            "worker": None,
            "skip_confirm": False,
        }
        self.active_tasks[tid] = task
        self._controls[tid] = ctrl
        self.answer = ""
        self.answer_is_error = False
        worker = threading.Thread(target=self._run_worker, args=(task, spec, settings, reply), daemon=True)
        ctrl["worker"] = worker
        self._sync_primary_locked()
        try:
            worker.start()
        except RuntimeError as exc:
            self._finish(task, str(exc), failed=True)
            raise

    def _drain_queue_locked(self) -> None:
        MAX_CONCURRENT = 4
        i = 0
        while i < len(self.queued_tasks) and len(self.active_tasks) < MAX_CONCURRENT:
            q_task, q_spec, q_settings, q_reply = self.queued_tasks[i]
            if q_task["mode"] == "drive" and any(t["mode"] == "drive" for t in self.active_tasks.values()):
                i += 1
                continue
            self.queued_tasks.pop(i)
            self._launch_task_locked(q_task, q_spec, q_settings, q_reply)

    def _stop_one_locked(self, tid: str) -> None:
        task = self.active_tasks.get(tid)
        ctrl = self._controls.get(tid)
        if task is None:
            return
        if ctrl is not None:
            ctrl["cancel"].set()
            ks = ctrl.get("killswitch")
            if ks is not None:
                ks.trigger("Stopped by user")
            bt = ctrl.get("brain_task")
            if bt is not None:
                try:
                    bt.get_loop().call_soon_threadsafe(bt.cancel)
                except Exception:
                    pass
        if self.pending_confirm and self.pending_confirm.get("task_id") == tid:
            self._confirm_allow = False
            if self._confirm_event is not None:
                self._confirm_event.set()
            self.pending_confirm = None
        self._finish(task, "", failed=False)

    def stop_task(self, task_id: str | None = None) -> None:
        with self.lock:
            if task_id:
                for idx, (q_task, _, _, q_reply) in enumerate(self.queued_tasks):
                    if q_task["id"] == task_id:
                        self.queued_tasks.pop(idx)
                        if q_reply is not None:
                            q_reply.put_nowait(("已从队列取消", True, len(self.session_context)))
                        self._sync_primary_locked()
                        self.broadcast()
                        return
                self._stop_one_locked(task_id)
                return
            # Global stop: clear queued tasks + stop all active tasks
            queued = list(self.queued_tasks)
            self.queued_tasks.clear()
            for _, _, _, q_reply in queued:
                if q_reply is not None:
                    q_reply.put_nowait(("已停止", True, len(self.session_context)))
            self._confirm_allow = False
            if self._confirm_event is not None:
                self._confirm_event.set()
            self.pending_confirm = None
            for tid in list(self.active_tasks.keys()):
                self._stop_one_locked(tid)
            self.broadcast()

    def start_task(self, text: str, mode: str | None = None, display: int | None = None,
                   *, delegated: bool = False, source: str | None = None,
                   reply: queue.Queue | None = None, timeout_s: float | None = None,
                   force_planner: bool = False) -> dict[str, Any]:
        prompt = text.strip()
        if not prompt:
            raise ValueError("请输入任务内容。")
        MAX_CONCURRENT = 4
        with self.lock:
            settings = load_settings()
            run_mode = mode or settings.get("mode") or "guide"
            if run_mode == "dry-run":
                run_mode = "guide"
            if run_mode not in ("guide", *LIVE_MODES):
                raise ValueError("未知的任务模式。")
            from .agent_runners import classify_work_intent

            work_intent = classify_work_intent(prompt, settings)
            live = run_mode in LIVE_MODES
            if work_intent == "desktop":
                if live and settings.get("drive_consent") is not True:
                    raise ValueError("Drive 和 Background 都会操作真实键鼠，请先在设置中授权。")
            spec = resolve_spec(settings["provider"], settings["model"])
            task_source = source if source in ("desktop", "voice", "mcp") else ("mcp" if delegated else "desktop")
            if work_intent == "coding":
                route, engine = "coding_runner", str(settings.get("coding_runner") or "pi")
            elif work_intent == "image":
                route, engine = "image_router", str(settings.get("image_route_mode") or "smart")
            else:
                route, engine = _resolve_execution_route(
                    settings, spec, prompt, run_mode, task_source, force_planner=force_planner
                )
                if route == "realtime" and engine:
                    rt.validate({**settings, "realtime_enabled": True}, require_key=True)
                _preflight(live)
            task = {
                "context_engine": f"live:{engine}" if (route == "realtime" and engine) else settings["provider"],
                "route": route,
                "source": task_source,
                "realtime_engine": engine if route == "realtime" else "",
                "execution_strategy": settings.get("execution_strategy", "smart"),
                "planner_model": settings["model"],
                "id": uuid.uuid4().hex[:8],
                "title": prompt,
                "mode": run_mode,
                "display": int(display or settings.get("display") or 1),
                "state": "active",
                "started": time.time(),
                "timeout_s": float(timeout_s) if timeout_s else None,
                "notes": [],
                "steps": [],
            }
            is_gui_drive = work_intent == "desktop" and run_mode == "drive"
            has_gui_drive = any(
                t.get("route") not in ("coding_runner", "image_router") and t["mode"] == "drive"
                for t in self.active_tasks.values()
            )
            if (is_gui_drive and has_gui_drive) or len(self.active_tasks) >= MAX_CONCURRENT:
                task["state"] = "queued"
                self.queued_tasks.append((task, spec, settings, reply))
                self._sync_primary_locked()
            else:
                self._launch_task_locked(task, spec, settings, reply)
            self.broadcast()
            return deepcopy(task)

    def _append_step(self, task: dict[str, Any], text: str) -> None:
        line = text.strip()
        if not line:
            return
        with self.lock:
            if self.active_tasks.get(task["id"]) is not task:
                return
            if task["steps"]:
                task["steps"][-1]["status"] = "done"
            task["steps"].append({"id": uuid.uuid4().hex[:6], "text": line, "status": "active"})
            task["steps"] = task["steps"][-40:]
            self._sync_primary_locked()
            self.broadcast()

    def resume_task(self, mode: str | None = None) -> dict[str, Any]:
        with self.lock:
            info = deepcopy(self.last_interrupted)
        if not info or not info.get("task"):
            raise ValueError("当前没有可继续的中断任务。")
        orig = str(info["task"]).strip()
        # Strip any prior resume wrapper so repeated resumes never snowball the prompt.
        while orig.startswith("继续上次中断未完成的任务："):
            orig = orig[len("继续上次中断未完成的任务："):].strip()
        for marker in ("\n上次中断前已执行：", "\n请直接观察当前屏幕"):
            if marker in orig:
                orig = orig.split(marker, 1)[0].strip()
        steps = [
            s for s in (info.get("steps") or [])
            if s and not str(s).startswith(("语义理解：", "turn ", "gate:", "decide "))
        ][-5:]
        steps_line = f"\n上次中断前已执行：{'; '.join(steps)}" if steps else ""
        prompt = (
            f"继续上次中断未完成的任务：{orig}{steps_line}\n"
            "请直接观察当前屏幕并从当前状态继续完成剩余步骤，不要重复已经生效的动作。"
        )
        return self.start_task(prompt, mode=mode)

    def dismiss_interrupted(self) -> bool:
        with self.lock:
            had = self.last_interrupted is not None
            self.last_interrupted = None
            if self.status_note == "已停止（可点击继续执行）":
                self.status_note = ""
        if had:
            self.broadcast()
        return True

    def _finish(self, task: dict[str, Any], summary: str, failed: bool) -> None:
        with self.lock:
            tid = task["id"]
            if self.active_tasks.get(tid) is not task:
                return
            ctrl = self._controls.pop(tid, None)
            self.active_tasks.pop(tid, None)
            stopped = bool(ctrl and ctrl["cancel"].is_set())
            if task["steps"]:
                task["steps"][-1]["status"] = "stopped" if stopped else "failed" if failed else "done"
            task["state"] = "stopped" if stopped or failed else task.get("outcome", "done")
            task["ended"] = time.time()
            self.recent.insert(0, task)
            del self.recent[20:]
            clean_steps = [
                s["text"]
                for s in task.get("steps", [])
                if s.get("text") and not s["text"].startswith(("turn ", "gate:", "interrupted:", "posted:"))
            ][-6:]
            interrupted = stopped or failed or task["state"] in ("stopped", "max_turns", "timeout")
            if load_settings().get("memory_enabled", True):
                self.session_context.append(
                    {
                        "context_engine": task.get("context_engine"),
                        "source": task.get("source"),
                        "search": task.get("search") if not failed else None,
                        "task": task["title"],
                        "mode": task["mode"],
                        "interrupted": interrupted,
                        "summary": (summary or ("已中断" if stopped else "失败" if failed else "已执行"))[:180],
                        "steps": clean_steps[-4:],
                        "ended": task["ended"],
                    }
                )
                del self.session_context[:-8]
            if interrupted:
                self.last_interrupted = {
                    "id": task["id"],
                    "task": task["title"],
                    "steps": clean_steps,
                    "reason": "已停止" if stopped else (summary or "任务未完成")[:100],
                }
            else:
                self.last_interrupted = None
            task["final_summary"] = summary
            task["failed"] = failed
            if load_settings().get("memory_enabled", True):
                try:
                    self.history.record_task_finish(task, summary, failed)
                except Exception:
                    pass
            self.answer = summary
            self.answer_is_error = failed
            self._drain_queue_locked()
            if self.active_tasks:
                self._sync_primary_locked()
            else:
                self.current = None
                self.status = "idle" if stopped else "error" if failed else task["state"]
                self.status_note = "已停止（可点击继续执行）" if stopped else summary[:120]
                seq = int(self.agent_cursor.get("seq", 0)) + 1
                self.agent_cursor = {
                    "visible": False,
                    "x": float(self.agent_cursor.get("x") or 0.0),
                    "y": float(self.agent_cursor.get("y") or 0.0),
                    "action": "hide",
                    "label": "",
                    "seq": seq,
                    "ts": time.time(),
                }
            self.broadcast()

    def _run_worker(self, task, spec, settings, reply=None):
        asyncio.run(self._run_session(task, spec, settings, reply))

    async def _run_session(self, task, spec, settings, reply):
        # The task loop must survive until its own WebSocket has shut down.
        # Only the socket may outlive _finish, never capture, input or the planner.
        closing = []
        tid = task["id"]
        try:
            with self.lock:
                ctrl = self._controls.get(tid)
                cancelled = ctrl is None or ctrl["cancel"].is_set()
            if cancelled:
                if reply is not None:
                    reply.put_nowait(("", True, len(self.session_context)))
                return
            try:
                if task.get("route") == "coding_runner":
                    from .agent_runners import run_coding_task

                    res = await asyncio.to_thread(
                        run_coding_task,
                        task["title"],
                        settings,
                        session_id=tid,
                        on_step=lambda msg: self._append_step(task, msg),
                        cancel_event=ctrl["cancel"] if ctrl else None,
                    )
                    task["runner"] = res.get("runner") or "pi"
                    task["workspace"] = res.get("workspace") or ""
                    if res.get("artifacts"):
                        task["artifacts"] = list(res["artifacts"])
                    if res.get("model"):
                        task["planner_model"] = res["model"]
                    summary = str(res.get("summary") or "已完成编程任务。")
                    failed = not bool(res.get("ok", False))
                elif task.get("route") == "image_router":
                    from .agent_runners import run_image_task

                    res = await asyncio.to_thread(
                        run_image_task,
                        task["title"],
                        settings,
                        on_step=lambda msg: self._append_step(task, msg),
                    )
                    task["runner"] = res.get("engine") or "image"
                    if res.get("artifacts"):
                        task["artifacts"] = list(res["artifacts"])
                    summary = str(res.get("summary") or "已完成图片任务。")
                    failed = not bool(res.get("ok", False))
                else:
                    options = {"closing": closing} if task.get("route") in ("joint", "realtime") else {}
                    summary, failed = await self._execute_brain(
                        task, spec, task["mode"] in LIVE_MODES, settings, **options
                    )
            except asyncio.CancelledError:
                summary, failed = "任务已取消", True
            except Exception as exc:
                summary, failed = str(exc), True
            with self.lock:
                self._finish(task, summary, failed)
                if reply is not None:
                    reply.put_nowait((summary, failed, len(self.session_context)))
        finally:
            if closing:
                await asyncio.gather(*closing, return_exceptions=True)

    def _build_decider(self, settings: dict[str, Any], planner_provider: Any, cfg: Any) -> Any:
        from .channels import build_provider_for_protocol
        from .decide import get_decider
        from .decide.structured import StructuredDecider
        from .providers import get_provider

        mode = str(settings.get("decider_mode") or "local").strip().lower()
        if mode == "laya":
            from .decide.laya import LayaDecider

            laya_url = str(settings.get("laya_url") or "http://127.0.0.1:8000/v1").strip()
            if laya_url in ("local", "inprocess"):
                if not _laya_installed():
                    return get_decider("local", cfg)
            else:
                import socket as _sock

                parts = urlsplit(laya_url if "://" in laya_url else f"http://{laya_url}")
                h = parts.hostname or "127.0.0.1"
                p = parts.port or (443 if parts.scheme == "https" else 80)
                try:
                    with _sock.create_connection((h, p), timeout=0.25):
                        pass
                except OSError:
                    # Laya HTTP server is not running; gracefully fall back to local rules
                    # instead of failing every step with ConnectError / TimeoutError.
                    return get_decider("local", cfg)

            return LayaDecider(
                model=str(settings.get("laya_model") or "").strip(),
                base_url=laya_url,
                api_key=cfg.api_key("laya"),
            )
        if mode == "systemone":
            from .decide.systemone import SystemOneDecider

            return SystemOneDecider(
                model=str(settings.get("systemone_model") or "omlab/VLX-Decide-1.0-2B").strip(),
                base_url=str(settings.get("systemone_url") or "http://127.0.0.1:8000").strip(),
                api_key=str(settings.get("systemone_api_key") or "").strip(),
            )
        if mode == "same":
            return StructuredDecider(planner_provider)
        if mode == "provider":
            dp = str(settings.get("decider_provider") or "").strip()
            dm = str(settings.get("decider_model") or "").strip()
            if dp:
                return StructuredDecider(get_provider(resolve_spec(dp, dm), cfg))
        if mode == "custom":
            url = str(settings.get("decider_url") or "").strip()
            model = str(settings.get("decider_model") or "").strip()
            proto = str(settings.get("decider_protocol") or "openai-chat").strip().lower()
            key = str(settings.get("decider_api_key") or "").strip() or None
            if proto == "systemone":
                from .decide.systemone import SystemOneDecider

                return SystemOneDecider(
                    model=model or str(settings.get("systemone_model") or "omlab/VLX-Decide-1.0-2B").strip(),
                    base_url=url or str(settings.get("systemone_url") or "http://127.0.0.1:8000").strip(),
                    api_key=key or str(settings.get("systemone_api_key") or "").strip(),
                )
            if url and model:
                return StructuredDecider(
                    build_provider_for_protocol(proto, model, url, key, vendor="decider-custom")
                )
        return get_decider("local", cfg)

    async def _execute_brain(
        self, task: dict[str, Any], spec: str, live: bool, settings: dict[str, Any], *, closing=None
    ) -> tuple[str, bool]:
        for k, v in (settings.get("api_keys") or {}).items():
            if v:
                os.environ[str(k)] = str(v)
        if settings.get("hf_endpoint"):
            os.environ["HF_ENDPOINT"] = str(settings["hf_endpoint"])

        from .act.backend import make_input_backend
        from .act.executor import Executor
        from .brain import Brain, BrainConfig
        from .capture.backends import adaptive_max_edge, make_backend
        from .capture.capturer import Capturer
        from .capture.displays import cursor_position, pick_display
        from .capture.gate import ChangeGate
        from .capture.ring import FrameRing
        from .clock import SessionClock
        from .desktop_engine import run_desktop, select_route
        from .providers import get_provider
        from .providers._http import aclose_all
        from .safety import KillSwitch, SafetyGate
        from .tasks import TaskStore
        from .telemetry import Telemetry

        killswitch = KillSwitch()
        tid = task["id"]
        with self.lock:
            ctrl = self._controls.get(tid)
            if self.active_tasks.get(tid) is not task or ctrl is None:
                return "", False
            ctrl["killswitch"] = killswitch

        clock = SessionClock()
        disp_idx = int(task.get("display") or settings.get("display") or 1)
        display = pick_display(disp_idx)
        is_bg = task["mode"] == "background"

        # Zero-LLM fast-path for unambiguous atomic commands (~80-150 ms, before any model init)
        if live and settings.get("fastpath_enabled", True):
            from .commands import parse_line
            from .fastpath import match_fastpath
            from .types import Frame

            fp = match_fastpath(
                task["title"],
                cx=max(1, int(display.width_pt // 2)),
                cy=max(1, int(display.height_pt // 2)),
            )
            if fp is not None:
                task["route"] = "instant"
                exec_backend = make_input_backend(True, background=is_bg, virtual_cursor=bool(settings.get("virtual_cursor", True)))
                executor = Executor(exec_backend, clock, killswitch, live=True, background=is_bg)
                geo_frame = Frame(b"", int(display.width_pt), int(display.height_pt), 0.0, display=display)
                try:
                    for i, line in enumerate(fp.lines, 1):
                        if killswitch.stopped:
                            return "已停止。", False
                        self._append_step(task, f"快路径：{line}")
                        cmd = parse_line(line, width=geo_frame.width, height=geo_frame.height, index=i)
                        res = await executor.execute(cmd, geo_frame)
                        if res.error:
                            return f"执行出错：{res.error}", True
                    return fp.summary, False
                finally:
                    executor.release_all()

        stt_spec = str(settings.get("stt") or "whisper-local")
        if stt_spec == "custom":
            stt_model = str(settings.get("stt_model") or "whisper-1").strip()
            stt_spec = f"openai-compatible:{stt_model}"
            if settings.get("stt_url"):
                os.environ["MYDIVE_OPENAI_COMPATIBLE_BASE_URL"] = str(settings["stt_url"]).strip()
            if settings.get("stt_api_key"):
                os.environ["OPENAI_COMPATIBLE_API_KEY"] = str(settings["stt_api_key"]).strip()

        spd = float(settings.get("speed") if settings.get("speed") is not None else 0.5)
        max_edge, jpeg_q = adaptive_max_edge(display, spd)
        resp_timeout = 0.45 if spd >= 0.8 else (1.0 if spd <= 0.2 else 0.65)
        route_kind, rt_engine = _resolve_execution_route(
            settings, spec, task["title"], task["mode"], str(task.get("source") or "desktop")
        )

        cfg = load_config(
            overrides={
                "provider": spec,
                "decider": "local",
                "stt": stt_spec,
                "stt_language": settings.get("voice_language", "zh"),
                "dry_run": not live,
                "runs_dir": str(Path.home() / ".mydive" / "runs"),
                "reasoning_effort": str(settings.get("reasoning_effort", "none")),
                "app_response_timeout_s": resp_timeout,
                "max_edge": max_edge,
                "jpeg_quality": jpeg_q,
                "exclude_bundle_ids": [] if (sys.platform != "darwin" or settings.get("let_model_see")) else [
                    "ai.mydive.app", "com.mydive.desktop", "com.github.Electron",
                ],
            }
        )
        from .desktop_engine import Route

        route = Route(route_kind, plan_first=False)
        realtime = None
        if route.kind == "realtime" and rt_engine:
            realtime = rt.DesktopRealtime({**settings, "realtime_enabled": True, "realtime_engine": rt_engine})
            realtime.closing = closing
        elif route.kind == "realtime":
            from .live import make_backend as make_live_backend

            realtime = make_live_backend(spec, cfg)
        # The safety decider may explicitly share the planner; never replace it
        # with a weaker one merely because a command matched locally.
        shared = str(settings.get("decider_mode", "local")).strip().lower() == "same"
        semantic_enabled = bool(settings.get("semantic_intent_enabled", True))
        need_provider = route.kind == "planner" or route.plan_first or shared
        provider = None
        if need_provider:
            provider = get_provider(spec, cfg)
        elif semantic_enabled and spec:
            try:
                provider = get_provider(spec, cfg)
            except Exception:
                provider = None
        decider = self._build_decider(settings, provider, cfg)
        if killswitch.stopped:
            return "", False

        # The agent pointer is part of drive execution, not an optional
        # decoration: always publish it so the user can see the virtual mouse
        # even when an older settings record disabled the former toggle.
        use_virtual_cursor = True

        def on_pointer(px: float, py: float, action: str, label: str = "") -> None:
            with self.lock:
                seq = int(self.agent_cursor.get("seq", 0)) + 1
                self.agent_cursor = {
                    "visible": action != "hide",
                    "x": round(float(px), 1),
                    "y": round(float(py), 1),
                    "action": action,
                    "label": label,
                    "seq": seq,
                    "ts": time.time(),
                }
            self.broadcast()

        ring = FrameRing(cfg.ring_size)
        backend = make_backend("auto", cfg.exclude_bundle_ids)
        background_input = bool(settings.get("background_input", False))
        input_background = is_bg or (live and background_input)
        input_mode = "background-process" if input_background else "foreground-cua"
        task["input_mode"] = input_mode
        self._append_step(task, f"输入路径：{input_mode}")
        exec_backend = make_input_backend(live, background=input_background, virtual_cursor=use_virtual_cursor)
        yield_gate = None
        if live and not is_bg:
            from .act.yield_gate import UserYieldGate

            yield_gate = UserYieldGate(
                mouse_move_s=1.5,
                mouse_click_s=2.5,
                key_s=2.8,
                on_yield=lambda reason: (
                    self._hide_agent_cursor(),
                    self._append_step(task, f"自动让位：{reason}（停手后自动恢复，连按 Esc 可彻底停止）"),
                ),
                on_resume=lambda: self._append_step(task, "已自动恢复执行"),
            )
        executor = Executor(
            exec_backend,
            clock,
            killswitch,
            live=live,
            background=input_background,
            virtual_cursor=use_virtual_cursor,
            pointer_speed=str(settings.get("pointer_speed") or "normal"),
            pointer_callback=on_pointer if use_virtual_cursor else None,
            yield_gate=yield_gate,
        )
        # Option C (SkyDive-style): record the user's starting physical cursor ONCE at task start,
        # glide smoothly target-to-target without per-step snap-back, listen for real user physical
        # mouse/keyboard input (untagged by OUR_TAG) to yield immediately, and restore to initial
        # cursor ONCE when the task completes naturally.
        initial_cursor: tuple[float, float] | None = None
        if live and not is_bg and hasattr(exec_backend, "cursor_position"):
            try:
                initial_cursor = exec_backend.cursor_position()
            except Exception:
                initial_cursor = None
        input_monitor = None
        if live and not is_bg and sys.platform in ("darwin", "win32"):
            try:
                import math as _math
                from .act.interrupt import UserInputMonitor

                tol_map = {"sensitive": 24.0, "standard": 55.0, "loose": 120.0}
                move_threshold = tol_map.get(str(settings.get("pointer_tolerance") or "standard").lower(), 55.0)
                started_mono = time.monotonic()
                move_anchor: list[tuple[float, float, float] | None] = [None]
                modifier_keycodes = (
                    {0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}
                    if sys.platform == "win32"
                    else {54, 55, 56, 57, 58, 59, 60, 61, 62, 63}
                )

                def _hard_stop(reason: str) -> None:
                    self._hide_agent_cursor()
                    killswitch.trigger(reason)

                def _yield(kind: str, reason: str, at: float) -> None:
                    if yield_gate is not None:
                        yield_gate.note_user_input(kind, reason, now=at)
                    else:
                        _hard_stop(reason)

                def _on_real_user_input(kind: str, keycode: int | None, at: float) -> None:
                    if killswitch.stopped or (at - started_mono) < 0.45:
                        return
                    if kind == "mouse_move":
                        pos = getattr(input_monitor, "last_pointer", None) if input_monitor is not None else None
                        if pos is None:
                            return
                        anc = move_anchor[0]
                        if anc is None or (at - anc[2]) > 0.35:
                            move_anchor[0] = (pos[0], pos[1], at)
                            return
                        if _math.hypot(pos[0] - anc[0], pos[1] - anc[1]) >= move_threshold:
                            move_anchor[0] = (pos[0], pos[1], at)
                            _yield(kind, "检测到物理鼠标移动，已暂时让位。", at)
                        return
                    if kind in ("mouse_down", "mouse_drag", "scroll"):
                        _yield(kind, "检测到物理鼠标输入，已暂时让位。", at)
                        return
                    if kind == "key_down" and (keycode is None or int(keycode) not in modifier_keycodes):
                        _yield(kind, "检测到物理键盘输入，已暂时让位。", at)

                input_monitor = UserInputMonitor(
                    killswitch,
                    on_user_input=_on_real_user_input,
                    on_kill=lambda: _hard_stop("检测到连按 Esc，已紧急停止任务。"),
                ).start()
                if input_monitor.error:
                    self._append_step(task, f"提示：物理输入监测不可用（{input_monitor.error}）")
                executor.user_event_count = lambda: input_monitor.user_events if input_monitor else 0
            except Exception:
                input_monitor = None
        tele = Telemetry(cfg.runs_dir, clock)
        tele.event("desktop_route", route=route.kind, mode=task["mode"],
                   source=task["source"], plan_first=route.plan_first, input_mode=input_mode)
        capturer = Capturer(
            backend,
            display,
            clock,
            ring,
            fps=cfg.fps,
            max_edge=cfg.max_edge,
            jpeg_quality=cfg.jpeg_quality,
            # A single typed character is much smaller than the whole-screen threshold.
            gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s, local_changes=live or realtime is not None),
            on_capture_lost=lambda: killswitch.trigger("屏幕采集中断"),
        )

        def on_line(msg: str) -> None:
            self._append_step(task, msg)

        last_confirm_target: dict[str, Any] | None = None

        async def on_confirm(cmd: Any, verdict: Any) -> bool:
            nonlocal last_confirm_target
            from .commands import describe_command

            with self.lock:
                c = self._controls.get(tid)
                if c is None or c["cancel"].is_set() or self.active_tasks.get(tid) is not task:
                    return False
                if c.get("skip_confirm"):
                    return True
            timeout_s = max(5, min(30, int(settings.get("countdown") or 8)))
            cid = uuid.uuid4().hex[:8]
            ev = threading.Event()
            # Acquire confirmation lock off the asyncio event loop so concurrent tasks
            # never freeze the loop, and guard the entire section with try/finally.
            await asyncio.to_thread(self._confirm_lock.acquire)
            allowed = False
            target_focus: dict[str, Any] | None = None
            registered = False
            try:
                # Snapshot the active target window after acquiring the confirm lock (so sequential
                # confirmations always read the live foreground app) and before showing the card.
                captured_target = await asyncio.to_thread(self._capture_caller_focus)
                if captured_target:
                    last_confirm_target = captured_target
                target_focus = captured_target or last_confirm_target
                raw_reason = str(getattr(verdict, "reason", "") or "高风险操作")
                is_human_verify = raw_reason.startswith("HUMAN_VERIFY:")
                eff_timeout = 300.0 if is_human_verify else timeout_s
                if is_human_verify:
                    parts = raw_reason[len("HUMAN_VERIFY:") :].split("|", 2)
                    hv_prov = parts[0] if len(parts) > 0 and parts[0] else "安全验证"
                    hv_url = parts[1] if len(parts) > 1 and parts[1] else describe_command(cmd)
                    hv_detail = parts[2] if len(parts) > 2 and parts[2] else "请在浏览器中手动完成验证后点击继续"
                    confirm_cmd_label = hv_url
                    confirm_reason = hv_detail
                    confirm_kind = "human_verification"
                    confirm_provider = hv_prov
                else:
                    confirm_cmd_label = describe_command(cmd)
                    confirm_reason = raw_reason
                    confirm_kind = "risky_action"
                    confirm_provider = ""
                with self.lock:
                    c = self._controls.get(tid)
                    if c is None or c["cancel"].is_set() or self.active_tasks.get(tid) is not task:
                        return False
                    if not is_human_verify and c.get("skip_confirm"):
                        return True
                    self._confirm_event = ev
                    self._confirm_allow = False
                    self.pending_confirm = {
                        "id": cid,
                        "task_id": tid,
                        "kind": confirm_kind,
                        "provider": confirm_provider,
                        "command": confirm_cmd_label,
                        "reason": confirm_reason,
                        "expires_at": time.time() + eff_timeout,
                        "timeout_s": eff_timeout,
                    }
                    self.status = "confirm"
                    self.status_note = (
                        f"等待手动完成 {confirm_provider} 人机验证"
                        if is_human_verify
                        else f"等待确认：{confirm_cmd_label}"
                    )
                    registered = True
                self.broadcast()
                await asyncio.to_thread(ev.wait, eff_timeout)
                with self.lock:
                    c = self._controls.get(tid)
                    allowed = bool(self._confirm_allow) and c is not None and not c["cancel"].is_set()
            finally:
                if registered:
                    with self.lock:
                        if self.pending_confirm and self.pending_confirm.get("id") == cid:
                            self.pending_confirm = None
                        if self._confirm_event is ev:
                            self._confirm_event = None
                        self._sync_primary_locked()
                    try:
                        self.broadcast()
                    except Exception:
                        pass
                self._confirm_lock.release()
            if allowed and target_focus:
                restored = await asyncio.to_thread(self._restore_caller_focus, target_focus)
                if not restored:
                    allowed = False
                    self._append_step(task, "确认已收到，但目标窗口未恢复到前台，已暂停此步")
                else:
                    await asyncio.sleep(0.12)
            return allowed

        gate = SafetyGate(
            decider,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            mode="off" if not live else cfg.risk_check,
            confirm=on_confirm,
            live=live,
            confirmations=bool(settings.get("confirm_risky", True)),
            fast_path=True,
        )
        tasks = TaskStore(":memory:", session=tele.session_id)
        ax_chain = None
        ax_elements = None
        if live and sys.platform in ("darwin", "win32"):
            from .act.ax import LiveAXElementStore, element_chain

            if sys.platform == "darwin":
                ax_chain = element_chain
            ax_elements = LiveAXElementStore(display)

        # Goal-driven execution: unlimited batches when max_batches is 0 (guarded by loop detection,
        # auto context compaction, and emergency stop shortcut).
        raw_batches = int(settings.get("max_batches") or 0)
        effective_turns = raw_batches if raw_batches > 0 else 0
        task_timeout_s = float(task.get("timeout_s") or 0.0)
        # Goal-driven completion by default (0 = no artificial time cutoff; guarded by loop detection & user stop).
        effective_seconds = task_timeout_s if task_timeout_s > 0 else 0.0

        from .model_meta import resolve_max_tokens

        is_local_decider = str(settings.get("decider_mode") or "local").strip().lower() == "local"
        eff_max_tokens = resolve_max_tokens(provider, role="planner") if provider is not None else None

        brain = Brain(
            provider=provider,
            decider=decider,
            ring=ring,
            executor=executor,
            gate=gate,
            clock=clock,
            telemetry=tele,
            tasks=tasks,
            killswitch=killswitch,
            printer=on_line,
            cursor=cursor_position,
            ax_chain=ax_chain,
            elements=ax_elements,
            config=BrainConfig(
                max_turns=effective_turns,
                guide=task["mode"] == "guide",
                background=task["mode"] == "background",
                local_plans=False,
                verify_done=not is_local_decider,
                early_done_threshold=None if is_local_decider else 0.8,
                replan_check=False if is_local_decider else None,
                max_seconds=effective_seconds,
                max_tokens=eff_max_tokens,
                frames_per_turn=cfg.frames_per_turn,
                app_response_timeout_s=cfg.app_response_timeout_s,
                coordinate_space=cfg.coordinate_space,
                language=cfg.stt_language,
                dry_run=not live,
                app_client=True,
                draw=task["mode"] == "guide",
                show_events=False,
            ),
        )
        brain.capturer = capturer
        brain.task_notes = task["notes"]
        brain.yield_gate = yield_gate
        ax_observer = None
        if live and not is_bg and sys.platform == "darwin":
            try:
                from .harness.ax_observer import AXInvalidationMonitor

                ax_observer = AXInvalidationMonitor(on_change=capturer.trigger_now).start()
                brain.ax_observer = ax_observer
            except Exception:
                ax_observer = None
        try:
            task_text = task["title"]
            from .act.executor import match_installed_apps_for_text
            from .intent import (
                format_intent_notes,
                needs_post_synthesis,
                synthesize_report,
                understand_intent,
            )

            matched_apps = match_installed_apps_for_text(task_text)
            brain.matched_apps = matched_apps
            history: list[str] = []
            with self.lock:
                if settings.get("memory_enabled", True) and self.session_context:
                    for prev in self.session_context[-5:]:
                        steps_brief = "; ".join(prev.get("steps") or [])
                        note_line = f"Previous turn: {prev['task']} -> {prev['summary']}"
                        if steps_brief:
                            note_line += f" (actions: {steps_brief[:160]})"
                        history.append(note_line)

            with self.lock:
                if killswitch.stopped or self.active_tasks.get(tid) is not task:
                    return "", False
                # Start screen capture immediately so Frame 1 is ready in parallel with intent parsing.
                capturer.start()

            intent_plan = None
            if semantic_enabled and task["mode"] != "guide":
                intent_timeout = 1.5 if route.kind == "realtime" else 2.5
                intent_plan = await understand_intent(
                    task_text,
                    provider,
                    history=history,
                    matched_apps=matched_apps,
                    source=str(task.get("source") or "desktop"),
                    language=cfg.stt_language,
                    timeout_s=intent_timeout,
                )
                with self.lock:
                    if self.active_tasks.get(tid) is task:
                        task["intent"] = intent_plan.to_dict()
                if intent_plan.source_llm or intent_plan.needs_content_report:
                    self._append_step(task, f"语义理解：{intent_plan.core_goal}")
                if (
                    intent_plan.kind == "clarify"
                    and intent_plan.clarify_question
                    and str(task.get("source") or "desktop") != "mcp"
                ):
                    with self.lock:
                        if self.active_tasks.get(tid) is task:
                            task["outcome"] = "asked"
                    return intent_plan.clarify_question, False

            with self.lock:
                if killswitch.stopped or self.active_tasks.get(tid) is not task:
                    return "", False
                req = tasks.add(task_text, activate=True)
                brain.note_task_id = req.id
                if matched_apps:
                    _browser_names = {"google chrome", "microsoft edge", "firefox", "safari", "brave browser", "arc"}
                    non_browsers = [a for a in matched_apps if a.strip().lower() not in _browser_names]
                    browsers_hit = [a for a in matched_apps if a.strip().lower() in _browser_names]
                    if non_browsers:
                        tasks.note_for(req.id, f"Matching installed apps on this computer: {', '.join(non_browsers)}")
                    if browsers_hit:
                        if intent_plan is not None and intent_plan.kind == "search_report":
                            tasks.note_for(
                                req.id,
                                f"Installed browser(s): {', '.join(browsers_hit)} — use direct `browser \"open https://...\"` + `browser \"read\"` (CDP/BiDi) instead of desktop `open`.",
                            )
                        else:
                            tasks.note_for(req.id, f"Matching installed apps on this computer: {', '.join(browsers_hit)}")
                for note_line in history:
                    tasks.note_for(req.id, note_line)
                intent_notes: list[str] = []
                if intent_plan is not None:
                    intent_notes = format_intent_notes(intent_plan, source=str(task.get("source") or "desktop"))
                    for line in intent_notes:
                        tasks.note_for(req.id, line)
                rt_context = "\n".join(history + intent_notes)
                bt = asyncio.create_task(
                    run_desktop(brain, task_text, route, realtime, rt_context)
                )
                if tid in self._controls:
                    self._controls[tid]["brain_task"] = bt
            result = await bt
            # Smart dual-brain resilience: if Realtime errored (e.g. quota/disconnect) while in
            # `smart` strategy and a Main Planner provider is available, seamlessly hand off to
            # Main Planner with any already-collected notes instead of failing the task.
            if (
                str(settings.get("execution_strategy") or "smart").strip().lower() == "smart"
                and route.kind == "realtime"
                and result.error
                and not killswitch.stopped
                and provider is not None
            ):
                self._append_step(task, f"实时通道异常（{str(result.error)[:60]}），已自动切换主规划大脑继续执行...")
                with self.lock:
                    if self.active_tasks.get(tid) is task:
                        task["route"] = "planner"
                        task["realtime_engine"] = ""
                        task["context_engine"] = settings["provider"]
                if task.get("notes"):
                    for nk, nv in task["notes"]:
                        tasks.note_for(req.id, f"已采集要点 - {nk}：{nv}")
                fallback_bt = asyncio.create_task(
                    run_desktop(brain, task_text, Route("planner", plan_first=False), None, "")
                )
                with self.lock:
                    if tid in self._controls:
                        self._controls[tid]["brain_task"] = fallback_bt
                result = await fallback_bt
            raw_sum = (result.summary or "").strip()
            said_last = (brain.said[-1] if getattr(brain, "said", None) else "").strip()
            if said_last and (not raw_sum or len(said_last) > len(raw_sum) + 20):
                raw_sum = said_last
            is_rt_only = str(settings.get("execution_strategy") or "smart").strip().lower() == "realtime"
            ledger = getattr(brain, "viewport_ledger", None)
            ledger_screens = int(ledger.screen_count) if ledger is not None else 0
            ledger_text = ledger.render_ledger(max_chars=7500) if ledger is not None and ledger_screens > 0 else ""
            browser_reads = getattr(brain, "_browser_reads", None) or []
            if browser_reads and not ledger_text:
                ledger_text = "\n\n---\n\n".join(browser_reads[-3:])[:7500]
                ledger_screens = max(ledger_screens, len(browser_reads[-3:]))
            if ledger_text:
                with self.lock:
                    if self.active_tasks.get(tid) is task:
                        task["ocr_ledger"] = ledger_text[:6000]
                        task["ledger_screens"] = ledger_screens
            eff_route = str(task.get("route") or route.kind or "")
            if (
                not is_rt_only
                and intent_plan is not None
                and not result.error
                and result.status == "done"
                and not killswitch.stopped
                and provider is not None
                and needs_post_synthesis(
                    intent_plan,
                    raw_sum,
                    ledger_screens=ledger_screens,
                    route_kind=eff_route,
                    scan_scroll_used=bool(getattr(brain, "scan_scroll_used", False)),
                )
            ):
                if hasattr(capturer, "trigger_now"):
                    capturer.trigger_now()
                    await asyncio.sleep(0.22)
                final_frame = ring.newest()
                ledger_frames = ledger.keyframes(max_frames=2) if ledger is not None and ledger_screens > 0 else []
                if ledger_text or (final_frame is not None and final_frame.jpeg):
                    step_msg = (
                        f"多屏账本校准：正在基于 {ledger_screens} 屏精准 OCR 整理完整结果..."
                        if ledger_screens >= 2
                        else "语义提炼：正在结合当前画面与 OCR 整理结果摘要..."
                    )
                    self._append_step(task, step_msg)
                    synth_t0 = brain.clock.now()
                    prev_sum = raw_sum
                    synth_diag: dict[str, Any] = {}
                    raw_sum = await synthesize_report(
                        intent_plan,
                        raw_sum,
                        final_frame,
                        provider,
                        source=str(task.get("source") or "desktop"),
                        language=cfg.stt_language,
                        timeout_s=28.0 if ledger_screens >= 2 else 16.0,
                        ledger_text=ledger_text,
                        ledger_frames=ledger_frames,
                        ledger_screens=ledger_screens,
                        route_kind=eff_route,
                        diag=synth_diag,
                    )
                    brain._log(
                        "synthesis_done",
                        changed=(raw_sum != prev_sum),
                        ms=round((brain.clock.now() - synth_t0) * 1000, 1),
                        ledger_screens=ledger_screens,
                        ledger_chars=len(ledger_text),
                        out_chars=len(raw_sum),
                        mode=synth_diag.get("mode", ""),
                        err=synth_diag.get("err", ""),
                    )
            steps_done = [s["text"] for s in task.get("steps", []) if s.get("text")]
            n_steps = len(steps_done)
            last_step = steps_done[-1] if steps_done else ""
            if result.error:
                summary = f"执行出错：{result.error}"
            elif raw_sum and not raw_sum.startswith("verified complete by step_done"):
                summary = raw_sum
            elif result.status == "done":
                summary = f"已完成（共执行 {n_steps} 步）" + (f"，最后一步：{last_step}" if last_step else "。")
            elif result.status == "max_turns":
                summary = f"已执行 {n_steps} 步（达到单轮上限），可继续补充指令接着做。" + (f"\n最后一步：{last_step}" if last_step else "")
            elif result.status == "asked":
                summary = raw_sum or "需要你进一步指示后继续。"
            else:
                summary = raw_sum or f"任务结束（{result.status}）"
            failed = result.status not in ("done", "asked", "max_turns", "unverified")
            if not failed:
                with self.lock:
                    if self.active_tasks.get(tid) is task:
                        task["outcome"] = result.status
            return summary, failed
        finally:
            if ax_observer is not None:
                try:
                    ax_observer.stop()
                except Exception:
                    pass
            if input_monitor is not None:
                try:
                    input_monitor.stop()
                except Exception:
                    pass
            # SkyDive-style task-end cursor return: restore once to where the user started,
            # ONLY when the task finished normally without any user intervention.
            if (
                initial_cursor is not None
                and live
                and not is_bg
                and not killswitch.stopped
                and (yield_gate is None or yield_gate.interventions == 0)
                and executor.held.button is None
                and hasattr(exec_backend, "glide_to")
            ):
                try:
                    await asyncio.to_thread(
                        exec_backend.glide_to,
                        initial_cursor[0],
                        initial_cursor[1],
                        speed="fast",
                    )
                except Exception:
                    pass
            self._hide_agent_cursor(broadcast=False)
            with self.lock:
                if tid in self._controls:
                    self._controls[tid]["brain_task"] = None
            executor.release_all()
            capturer.stop()
            await aclose_all()
            tele.close()
            tasks.close()


def make_handler(runtime: DesktopRuntime):
    class Handler(BaseHTTPRequestHandler):
        _cors_origin: str | None = None

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            # Check before dispatch, including simple POSTs, OPTIONS and SSE.
            host = self.headers.get("Host", "").lower()
            port = self.server.server_port
            hosts = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}
            if port == 80:
                hosts.update(("127.0.0.1", "localhost", "[::1]"))
            origin = self.headers.get("Origin")
            allowed = origin == f"http://{host}" or (
                origin is None and self.headers.get("Sec-Fetch-Site") != "cross-site"
            )
            # Electron 35 omits Origin entirely on file: GETs (including SSE).
            if origin in (None, "null", "file://") and not allowed:
                # Electron loads file: pages. Sandboxed web frames can also send
                # null, so do not allow ordinary browsers through that exception.
                ua = self.headers.get("User-Agent", "")
                allowed = "Electron/" in ua or (
                    "Sec-Fetch-Site" not in self.headers and "Mozilla/" not in ua
                )
            if (
                not allowed or host not in hosts
                or len(self.headers.get_all("Host", [])) != 1
                or len(self.headers.get_all("Origin", [])) > 1
            ):
                self._send_json(403, {"error": "来源不受信任。"})
                return False
            self._cors_origin = origin
            return True

        def _send_packet(self, body: bytes = b"") -> None:
            """Flush HTTP status, headers, and body in a single socket write.

            Some Windows WFP/LSP security filters (e.g. DGS/Huorong) drop the
            second send() on localhost sockets when headers and body are split.
            """
            if self._cors_origin is not None:
                self.send_header("Access-Control-Allow-Origin", self._cors_origin)
            self.send_header("Vary", "Origin")
            buf = getattr(self, "_headers_buffer", [])
            buf.append(b"\r\n")
            if body:
                buf.append(body)
            payload = b"".join(buf)
            self._headers_buffer = []
            self.wfile.write(payload)

        def _send_json(self, code: int, data: Any) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(raw)))
            self._send_packet(raw)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Connection", "close")
            self._send_packet()

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/api/health":
                self._send_json(200, {"ok": True, "platform": sys.platform})
                return
            if path == "/api/state":
                self._send_json(200, runtime.snapshot())
                return
            if path == "/api/permissions":
                self._send_json(200, desktop_permissions())
                return
            if path == "/api/accounts/cli-status":
                from .accounts import detect

                self._send_json(200, detect())
                return
            if path == "/api/accounts/cli-models":
                from .accounts import codex_models

                self._send_json(200, {"models": codex_models()})
                return
            if path == "/api/voice/status":
                from .audio import local_speech, local_tts

                with runtime.lock:
                    dl = dict(runtime.voice_download)
                    tts_dl = dict(runtime.tts_download)
                stt_cat = local_speech.catalog()
                tts_cat = local_tts.catalog()
                self._send_json(
                    200,
                    {
                        "runtime": local_speech.runtime_available(),
                        "sherpa_runtime": local_speech.sherpa_available(),
                        "python_supported": local_speech.python_supported(),
                        "models": {m["id"]: m["installed"] for m in stt_cat},
                        "stt_catalog": stt_cat,
                        "tts_models": {m["id"]: m["installed"] for m in tts_cat},
                        "tts_catalog": tts_cat,
                        "download": dl,
                        "tts_download": tts_dl,
                    },
                )
                return
            if path == "/api/voice/tts-voices":
                self._send_json(200, {"voices": runtime.list_tts_voices()})
                return
            if path == "/api/decider/laya/status":
                self._send_json(200, runtime.laya_status())
                return
            if path == "/api/mcp/status":
                self._send_json(200, runtime.mcp_status())
                return
            if path == "/api/browser/status":
                from .browser_cdp import cdp_status

                self._send_json(200, asyncio.run(cdp_status()))
                return
            if path == "/api/history":
                qs = parse_qs(urlsplit(self.path).query)
                q = (qs.get("q") or [""])[0]
                st = (qs.get("status") or ["all"])[0]
                src = (qs.get("source") or ["all"])[0]
                try:
                    limit = int((qs.get("limit") or ["80"])[0])
                except ValueError:
                    limit = 80
                try:
                    offset = int((qs.get("offset") or ["0"])[0])
                except ValueError:
                    offset = 0
                self._send_json(200, runtime.list_history(q=q, status=st, source=src, limit=limit, offset=offset))
                return
            if path.startswith("/api/history/"):
                sid = unquote(path[len("/api/history/") :]).strip()
                detail = runtime.get_history_detail(sid)
                if detail is None:
                    self._send_json(404, {"error": "not found"})
                else:
                    self._send_json(200, detail)
                return
            if path == "/api/quick/search":
                qs = parse_qs(urlsplit(self.path).query)
                q = (qs.get("q") or [""])[0]
                kind = (qs.get("kind") or ["all"])[0]
                try:
                    limit = int((qs.get("limit") or ["20"])[0])
                except ValueError:
                    limit = 20
                self._send_json(200, runtime.quick_index.search(q, kind=kind, limit=limit))
                return
            if path == "/api/quick/status":
                self._send_json(200, runtime.quick_index.status())
                return
            if path == "/api/extensions/status":
                from .extensions import detect_extensions

                self._send_json(200, detect_extensions(load_settings()))
                return
            if path == "/api/extensions/memory":
                from .extensions import memory_path, read_memory

                self._send_json(200, {"path": str(memory_path()), "content": read_memory()})
                return
            if path == "/api/events":
                with runtime.lock:
                    initial = json.dumps(runtime.snapshot(), ensure_ascii=False)
                    q = runtime.subscribe()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self._send_packet(f"data: {initial}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=5)
                            self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                        except queue.Empty:
                            # Emit a real SSE event so renderer EventSource refreshes lastSseAt
                            # and avoids unnecessary fallback /api/state polling while idle.
                            self.wfile.write(b"event: ping\ndata: {}\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    runtime.unsubscribe(q)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            try:
                body = self._read_json()
                if path == "/api/settings":
                    self._send_json(200, runtime.update_settings(body))
                    return
                if path == "/api/realtime/test":
                    self._send_json(200, asyncio.run(rt.probe(load_settings(), body.get("engine"))))
                    return
                if path == "/api/text/optimize":
                    source = str(body.get("source") or "desktop")
                    self._send_json(200, {"text": runtime.optimize_text(str(body.get("text") or ""), source)})
                    return
                if path == "/api/task/run":
                    task = runtime.start_task(
                        str(body.get("text") or ""),
                        body.get("mode"),
                        source=str(body.get("source") or "desktop"),
                    )
                    self._send_json(200, {"task": task})
                    return
                if path == "/api/task/resume":
                    task = runtime.resume_task(body.get("mode"))
                    self._send_json(200, {"task": task})
                    return
                if path == "/api/task/dismiss":
                    ok = runtime.dismiss_interrupted()
                    self._send_json(200, {"ok": ok})
                    return
                if path == "/api/task/stop":
                    tid = str(body.get("id") or "").strip() or None
                    runtime.stop_task(tid)
                    self._send_json(200, {"ok": True})
                    return
                if path == "/api/browser/op":
                    from .headless_tools import run_browser_op

                    self._send_json(200, asyncio.run(run_browser_op(body)))
                    return
                if path == "/api/task/confirm":
                    ok = runtime.resolve_confirm(
                        str(body.get("id") or ""),
                        bool(body.get("allow", False)),
                        bool(body.get("skip_rest", False)),
                    )
                    self._send_json(200, {"ok": ok})
                    return
                if path == "/api/decider/laya/install":
                    self._send_json(200, {"ok": True, "install": runtime.start_laya_install()})
                    return
                if path == "/api/decider/laya/start":
                    self._send_json(200, runtime.start_laya_server())
                    return
                if path == "/api/decider/laya/stop":
                    self._send_json(200, runtime.stop_laya_server())
                    return
                if path == "/api/decider/laya/uninstall":
                    self._send_json(200, runtime.uninstall_laya())
                    return
                if path == "/api/decider/test":
                    from .decide.systemone import probe_endpoint

                    res = probe_endpoint(
                        str(body.get("url") or "").strip(),
                        str(body.get("api_key") or "").strip(),
                    )
                    self._send_json(200, res)
                    return
                if path == "/api/history/clear":
                    scope = str(body.get("scope") or "all")
                    self._send_json(200, runtime.clear_history(scope=scope))
                    return
                if path == "/api/history/delete":
                    sid = str(body.get("id") or "").strip()
                    self._send_json(200, runtime.delete_history_item(sid))
                    return
                if path == "/api/history/rerun":
                    sid = str(body.get("id") or "").strip()
                    task = runtime.rerun_history_item(sid, resume=False)
                    self._send_json(200, {"task": task})
                    return
                if path == "/api/history/resume":
                    sid = str(body.get("id") or "").strip()
                    task = runtime.rerun_history_item(sid, resume=True)
                    self._send_json(200, {"task": task})
                    return
                if path == "/api/quick/launch":
                    self._send_json(200, runtime.quick_index.launch_item(str(body.get("path") or "")))
                    return
                if path == "/api/quick/reveal":
                    self._send_json(200, runtime.quick_index.reveal_item(str(body.get("path") or "")))
                    return
                if path == "/api/quick/reindex":
                    self._send_json(200, runtime.quick_index.reindex_files())
                    return
                if path == "/api/extensions/memory":
                    from .extensions import write_memory

                    self._send_json(200, write_memory(str(body.get("content") or "")))
                    return
                if path == "/api/extensions/run-coding":
                    from .agent_runners import run_coding_task

                    res = run_coding_task(
                        str(body.get("prompt") or ""),
                        load_settings(),
                        workspace=str(body.get("workspace") or ""),
                        project_name=str(body.get("project_name") or ""),
                        runner=str(body.get("runner") or ""),
                    )
                    self._send_json(200, res)
                    return
                if path == "/api/extensions/image":
                    from .agent_runners import run_image_task

                    res = run_image_task(
                        str(body.get("prompt") or ""),
                        load_settings(),
                        input_paths=list(body.get("input_paths") or []),
                        mode=str(body.get("mode") or ""),
                        output_dir=str(body.get("output_dir") or ""),
                    )
                    self._send_json(200, res)
                    return
                if path == "/api/session/reset":
                    self._send_json(200, {"ok": True, "state": runtime.reset_session()})
                    return
                if path == "/api/mcp/start":
                    self._send_json(200, runtime.start_mcp_http(persist=True))
                    return
                if path == "/api/mcp/stop":
                    self._send_json(200, runtime.stop_mcp_http(persist=True))
                    return
                if path == "/api/mcp/regen-token":
                    self._send_json(200, runtime.regen_mcp_token())
                    return
                if path == "/api/mcp/rpc":
                    val = runtime.mcp_rpc(str(body.get("op") or ""), dict(body.get("args") or {}))
                    self._send_json(200, {"value": val})
                    return
                if path == "/api/voice/install":
                    model_id = str(body.get("model") or "whisper:turbo")
                    dl = runtime.start_voice_install(model_id)
                    self._send_json(200, {"ok": True, "download": dl})
                    return
                if path == "/api/voice/search":
                    from .audio import local_speech, local_tts

                    settings = load_settings()
                    if settings.get("hf_endpoint"):
                        os.environ["HF_ENDPOINT"] = str(settings["hf_endpoint"])
                    kind = str(body.get("kind") or "stt").strip().lower()
                    q = str(body.get("query") or "").strip()
                    items = local_tts.search_hf(q) if kind == "tts" else local_speech.search_hf(q)
                    self._send_json(200, {"items": items})
                    return
                if path == "/api/voice/add-repo":
                    from .audio import local_speech, local_tts

                    settings = load_settings()
                    if settings.get("hf_endpoint"):
                        os.environ["HF_ENDPOINT"] = str(settings["hf_endpoint"])
                    kind = str(body.get("kind") or "stt").strip().lower()
                    repo = str(body.get("repo") or "").strip()
                    spec = local_tts.register_hf_repo(repo) if kind == "tts" else local_speech.register_hf_repo(repo)
                    self._send_json(200, {"ok": True, "id": spec})
                    return
                if path == "/api/voice/remove":
                    model_id = str(body.get("model") or "").strip()
                    st = runtime.remove_voice_model(model_id)
                    self._send_json(200, {"ok": True, "state": st})
                    return
                if path == "/api/voice/tts/install":
                    model_id = str(body.get("model") or "tts:melo-zh-en")
                    dl = runtime.start_tts_install(model_id)
                    self._send_json(200, {"ok": True, "download": dl})
                    return
                if path == "/api/voice/tts/remove":
                    model_id = str(body.get("model") or "").strip()
                    st = runtime.remove_tts_model(model_id)
                    self._send_json(200, {"ok": True, "state": st})
                    return
                if path == "/api/voice/speak":
                    settings = load_settings()
                    runtime.speak(
                        str(body.get("text") or ""),
                        voice=str(body.get("voice") if "voice" in body else settings.get("tts_voice", "")),
                        rate=float(body.get("rate") if "rate" in body else settings.get("tts_rate", 1.0)),
                        engine=body.get("engine"),
                        model=body.get("model"),
                        speaker=body.get("speaker"),
                    )
                    self._send_json(200, {"ok": True})
                    return
                if path == "/api/voice/stop-speak":
                    runtime.stop_speak()
                    self._send_json(200, {"ok": True})
                    return
                if path == "/api/live/start":
                    eng = str(body.get("engine") or "auto")
                    lv = runtime.live_voice.start(engine=eng)
                    self._send_json(200, {"ok": True, "live_voice": lv})
                    return
                if path == "/api/live/stop":
                    lv = runtime.live_voice.stop()
                    self._send_json(200, {"ok": True, "live_voice": lv})
                    return
                if path == "/api/live/mute":
                    lv = runtime.live_voice.set_muted(bool(body.get("muted", False)))
                    self._send_json(200, {"ok": True, "live_voice": lv})
                    return
                if path == "/api/live/interrupt":
                    lv = runtime.live_voice.interrupt()
                    self._send_json(200, {"ok": True, "live_voice": lv})
                    return
                if path == "/api/live/audio":
                    import base64

                    pcm_b64 = str(body.get("pcm_b64") or "")
                    rate = int(body.get("rate") or 16000)
                    accepted = False
                    if pcm_b64:
                        accepted = runtime.live_voice.feed_audio(base64.b64decode(pcm_b64), rate)
                    self._send_json(200, {"ok": accepted})
                    return
                if path == "/api/voice/transcribe":
                    import base64
                    from .audio import local_speech
                    from .audio.stt import make_stt

                    pcm_b64 = str(body.get("pcm_b64") or "")
                    rate = int(body.get("rate") or 16000)
                    speculative = bool(body.get("speculative", False))
                    if not pcm_b64:
                        raise ValueError("未收到音频数据。")
                    pcm = base64.b64decode(pcm_b64)
                    if len(pcm) < 640:
                        if speculative:
                            self._send_json(200, {"text": "", "speculative": True})
                            return
                        raise ValueError("录音时间过短，请重试。")
                    settings = load_settings()
                    for k, v in (settings.get("api_keys") or {}).items():
                        if v:
                            os.environ[str(k)] = str(v)
                    if settings.get("hf_endpoint"):
                        os.environ["HF_ENDPOINT"] = str(settings["hf_endpoint"])
                    stt_spec = str(settings.get("stt") or "whisper:small")
                    if speculative and (not local_speech.is_local(stt_spec) or not local_speech.installed(stt_spec)):
                        self._send_json(200, {"text": "", "stt": stt_spec, "speculative": True})
                        return
                    if stt_spec == "custom":
                        stt_model = str(settings.get("stt_model") or "whisper-1").strip()
                        stt_spec = f"openai-compatible:{stt_model}"
                        if settings.get("stt_url"):
                            os.environ["MYDIVE_OPENAI_COMPATIBLE_BASE_URL"] = str(settings["stt_url"]).strip()
                        if settings.get("stt_api_key"):
                            os.environ["OPENAI_COMPATIBLE_API_KEY"] = str(settings["stt_api_key"]).strip()
                    elif stt_spec == "whisper-local" and settings.get("stt_url"):
                        os.environ["MYDIVE_WHISPER_LOCAL_BASE_URL"] = str(settings["stt_url"]).strip()
                    elif local_speech.is_local(stt_spec) and not local_speech.installed(stt_spec):
                        local_speech.install(stt_spec)
                    cfg = load_config(
                        overrides={
                            "stt": stt_spec,
                            "stt_language": settings.get("voice_language", "zh"),
                        }
                    )
                    stt_lock = getattr(runtime, "_stt_lock", None)
                    if stt_lock is None:
                        stt_lock = threading.Lock()
                        runtime._stt_lock = stt_lock
                    if speculative and not stt_lock.acquire(blocking=False):
                        self._send_json(200, {"text": "", "stt": stt_spec, "speculative": True})
                        return
                    try:
                        if not speculative:
                            stt_lock.acquire()
                        stt = make_stt(stt_spec, cfg)
                        text = asyncio.run(stt.transcribe(pcm, rate))
                    finally:
                        stt_lock.release()
                    self._send_json(200, {"text": (text or "").strip(), "stt": stt_spec, "speculative": speculative})
                    return
                if path == "/api/channels":
                    ch = CustomChannel(
                        id=str(body.get("id") or ""),
                        name=str(body.get("name") or ""),
                        protocol=str(body.get("protocol") or "openai-chat"),
                        base_url=str(body.get("base_url") or ""),
                        api_key=str(body.get("api_key") or ""),
                        fetched_models=[str(m) for m in (body.get("fetched_models") or []) if m],
                        selected_models=[str(m) for m in (body.get("selected_models") or []) if m],
                        enabled=bool(body.get("enabled", True)),
                    )
                    saved = upsert_channel(ch)
                    runtime.broadcast()
                    self._send_json(200, {"channel": asdict(saved), "state": runtime.snapshot()})
                    return
                if path == "/api/channels/fetch":
                    models = fetch_upstream_models(
                        str(body.get("protocol") or "openai-chat"),
                        str(body.get("base_url") or ""),
                        str(body.get("api_key") or ""),
                        use_bearer=bool(body.get("use_bearer", False)),
                    )
                    self._send_json(200, {"models": models})
                    return
                if path == "/api/accounts":
                    kind = str(body.get("kind") or "codex")
                    preset = SUBSCRIPTION_PRESETS.get(kind, SUBSCRIPTION_PRESETS["codex"])
                    acc = SubscriptionAccount(
                        id=str(body.get("id") or f"{kind}-{uuid.uuid4().hex[:4]}"),
                        kind=kind,
                        name=str(body.get("name") or preset["name"]),
                        auth_mode=str(body.get("auth_mode") or preset["auth_mode"]),
                        protocol=str(body.get("protocol") or preset["protocol"]),
                        base_url=str(body.get("base_url") or preset["base_url"]),
                        access_token=str(body.get("access_token") or ""),
                        refresh_token=str(body.get("refresh_token") or ""),
                        expires_at=float(body.get("expires_at") or 0.0),
                        client_id=str(body.get("client_id") or preset.get("client_id") or ""),
                        client_secret=str(body.get("client_secret") or ""),
                        authorize_url=str(body.get("authorize_url") or preset["authorize_url"]),
                        token_url=str(body.get("token_url") or preset["token_url"]),
                        scope=str(body.get("scope") or preset["scope"]),
                        fetched_models=[str(m) for m in (body.get("fetched_models") or []) if m and str(m).lower() != "default"],
                        selected_models=[str(m) for m in (body.get("selected_models") or []) if m and str(m).lower() != "default"],
                        enabled=bool(body.get("enabled", True)),
                    )
                    saved = upsert_account(acc)
                    runtime.broadcast()
                    self._send_json(200, {"account": asdict(saved), "state": runtime.snapshot()})
                    return
                if path == "/api/accounts/fetch":
                    from .subscriptions import decode_chatgpt_account_id, fetch_codex_subscription_models

                    acc_kind = str(body.get("kind") or "").strip().lower()
                    tok = str(body.get("access_token") or "").strip()
                    if (acc_kind == "codex" or "chatgpt.com/backend-api" in str(body.get("base_url") or "")) and decode_chatgpt_account_id(tok):
                        models = fetch_codex_subscription_models(tok)
                    else:
                        models = fetch_upstream_models(
                            str(body.get("protocol") or "openai-chat"),
                            str(body.get("base_url") or ""),
                            tok,
                            use_bearer=bool(body.get("auth_mode", "oauth") != "cli"),
                        )
                    self._send_json(200, {"models": models})
                    return
                if path.startswith("/api/accounts/") and path.endswith("/login"):
                    aid = unquote(path[len("/api/accounts/") : -len("/login")])
                    acc = oauth_login(aid)
                    runtime.broadcast()
                    self._send_json(200, {"account": asdict(acc), "state": runtime.snapshot()})
                    return
                self._send_json(404, {"error": "not found"})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

        def do_DELETE(self):
            path = urlsplit(self.path).path
            if path.startswith("/api/channels/"):
                cid = unquote(path[len("/api/channels/") :])
                ok = remove_channel(cid)
                runtime.broadcast()
                self._send_json(200, {"removed": ok, "state": runtime.snapshot()})
                return
            if path.startswith("/api/accounts/"):
                aid = unquote(path[len("/api/accounts/") :])
                ok = remove_account(aid)
                runtime.broadcast()
                self._send_json(200, {"removed": ok, "state": runtime.snapshot()})
                return
            if path.startswith("/api/history/"):
                sid = unquote(path[len("/api/history/") :]).strip()
                self._send_json(200, runtime.delete_history_item(sid))
                return
            self._send_json(404, {"error": "not found"})

        def log_message(self, format, *args):
            return

    return Handler


class _BridgeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def serve_desktop(host: str = "127.0.0.1", port: int = 8766) -> int:
    import atexit
    import base64
    import signal

    audio_pipe_enabled = os.environ.get("MYDIVE_AUDIO_PIPE") == "1"
    stdout_lock = threading.Lock()

    def _emit_audio(msg: dict[str, Any]) -> None:
        if not audio_pipe_enabled:
            return
        line = "__MYDIVE_LIVE__" + json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n"
        with stdout_lock:
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except Exception:
                pass

    runtime = DesktopRuntime(emit_audio=_emit_audio)
    server = _BridgeHTTPServer((host, port), make_handler(runtime))
    atexit.register(runtime.stop_mcp_http)
    atexit.register(runtime.live_voice.stop)

    if audio_pipe_enabled:
        def _audio_pipe_reader() -> None:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    if msg.get("type") == "audio":
                        b64 = msg.get("pcm_b64") or ""
                        if b64:
                            runtime.live_voice.feed_audio(base64.b64decode(b64), int(msg.get("rate") or 16000))
                except Exception:
                    continue

        threading.Thread(target=_audio_pipe_reader, daemon=True, name="mydive-audio-pipe-in").start()

    # Auto-restore HTTP MCP server on startup if user had it running before restarting MyDive
    if bool(load_settings().get("mcp_http_autostart", False)):
        threading.Thread(target=lambda: runtime.start_mcp_http(persist=False), daemon=True).start()

    _shutting_down = threading.Event()

    def _shutdown_worker() -> None:
        try:
            runtime.live_voice.stop()
        except Exception:
            pass
        try:
            runtime.stop_mcp_http(persist=False)
        except Exception:
            pass
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        os._exit(0)

    def _on_signal(_signum, _frame):
        # Never acquire locks or wait on subprocesses directly inside a signal handler
        # (can deadlock the main thread and leave port 8766 wedged).
        if not _shutting_down.is_set():
            _shutting_down.set()
            threading.Thread(target=_shutdown_worker, daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                pass

    with stdout_lock:
        print(f"mydive desktop bridge listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runtime.live_voice.stop()
        runtime.stop_mcp_http()
        server.server_close()
    return 0
