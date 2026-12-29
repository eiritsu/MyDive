"""Independent desktop realtime settings. Never probe with user content."""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
import time
from contextlib import suppress

ENGINES = {
    "openai": {"title": "OpenAI Realtime", "key": "OPENAI_API_KEY",
               "models": ["gpt-realtime-2.1", "gpt-realtime", "gpt-realtime-mini"]},
    "gemini": {"title": "Gemini Live", "key": "GEMINI_API_KEY",
               "models": ["gemini-3.8-live", "gemini-4-live", "gemini-2.5-flash-native-audio-preview-12-2025"]},
}
DEFAULTS = {"realtime_enabled": False, "realtime_engine": "openai",
            "realtime_openai_model": "auto", "realtime_gemini_model": "auto"}
# The old planner injects saved keys into os.environ during a task. A deleted
# key must not be resurrected by that process-local copy.
START_KEYS = {v["key"]: os.environ.get(v["key"], "") for v in ENGINES.values()}


def key_for(settings, engine):
    env = ENGINES[engine]["key"]
    return str((settings.get("api_keys") or {}).get(env) or START_KEYS[env]).strip()


def migrate(settings, raw):
    """Old desktop versions stored the live engine in the planner slot."""
    for engine, item in ENGINES.items():
        if str(raw.get("provider", "")).strip().lower() != item["title"].lower():
            continue
        settings.update(provider="DeepSeek", model="deepseek-chat", realtime_engine=engine,
                        realtime_enabled=raw.get("realtime_enabled", True) is True)
        model = raw.get("model")
        if model in item["models"]:
            settings[f"realtime_{engine}_model"] = model
        break


def validate(settings, *, require_key=True):
    engine = settings.get("realtime_engine")
    if not isinstance(engine, str) or engine not in ENGINES:
        raise ValueError("请选择 OpenAI Realtime 或 Gemini Live。")
    if type(settings.get("realtime_enabled")) is not bool:
        raise ValueError("实时开关应为开启或关闭。")
    for name, item in ENGINES.items():
        if settings.get(f"realtime_{name}_model") not in ["auto", *item["models"]]:
            raise ValueError("请选择与实时引擎匹配的模型。")
    if require_key and settings["realtime_enabled"] and not key_for(settings, engine):
        raise ValueError(f"请先保存 {ENGINES[engine]['title']} 的 API Key。")


def _backend(engine, model, key, *, speak=False):
    if engine == "openai":
        from .live.openai import OpenAIRealtimeBackend

        return OpenAIRealtimeBackend(model, api_key=key, speak=speak)
    from .live.gemini import GeminiLiveBackend

    return GeminiLiveBackend(model, api_key=key)


def _transient(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return status in (502, 503, 504)
    if isinstance(exc, socket.gaierror):
        return True
    return isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, EOFError, TimeoutError))


def _error(exc):
    # Never include transport bodies, credentials or server-generated close reasons.
    status = getattr(getattr(exc, "response", None), "status_code", None)
    msg = str(exc).lower()
    if status == 401 or any(t in msg for t in ("invalid_api_key", "api key not valid", "unauthenticated")):
        return "密钥验证失败，请重新保存 API Key。"
    if status == 429 or "resource_exhausted" in msg or "rate_limit" in msg:
        return "请求受限，请检查账户额度或稍后重试。"
    if isinstance(exc, TimeoutError):
        return "会话握手超时，请检查网络。"
    if status == 403 or "permission_denied" in msg:
        return "请检查实时服务权限和模型访问权限。"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "实时服务证书验证失败，请检查系统时间及代理设置。"
    if isinstance(exc, socket.gaierror):
        return "实时服务域名解析失败，请检查网络或代理设置。"
    if isinstance(status, int) and 400 <= status <= 599:
        return f"实时服务握手失败（HTTP {status}），请检查服务状态或代理设置。"
    if isinstance(exc, (ConnectionError, EOFError)):
        return "实时连接在握手期间断开，请检查网络或代理设置。"
    if isinstance(exc, ssl.SSLError):
        return "实时服务 TLS 握手失败，请检查网络或代理设置。"
    return "实时会话初始化失败，请在设置中测试实时连接。"


class DesktopRealtime:
    """Only try other models of the same vendor before the first user frame."""

    def __init__(self, settings, engine=None, *, speak: bool = False):
        self.vendor = settings["realtime_engine"] if engine is None else engine
        if not isinstance(self.vendor, str) or self.vendor not in ENGINES:
            raise ValueError("请选择支持的实时引擎。")
        item = ENGINES[self.vendor]
        self._key = key_for(settings, self.vendor)
        if not self._key:
            raise ValueError(f"请先保存 {item['title']} 的 API Key。")
        model = settings[f"realtime_{self.vendor}_model"]
        if model not in ["auto", *item["models"]]:
            raise ValueError("实时模型与引擎不匹配。")
        self.models = item["models"] if model == "auto" else [model]
        self.speak = bool(speak)
        self.active = None
        self.closing = None

    async def connect(self, system, tools):
        # Retry only before any user frame, request or action, once in total.
        candidates = list(self.models)
        retried = False
        while candidates:
            model = candidates.pop(0)
            client = _backend(self.vendor, model, self._key, speak=self.speak)
            try:
                async with asyncio.timeout(8):
                    await client.connect(system, tools)
                    if self.vendor == "openai":
                        await client.wait_for_session_update()
                self.active = client
                return
            except Exception as exc:
                reason = _error(exc)
                msg = str(exc).lower()
                unavailable = any(t in msg for t in ("model_not_found", "invalid_model", "not_found",
                                                        "model not found", "not supported for bidi",
                                                        "is not found", "does not exist", "model_not_supported"))
                if not retried and _transient(exc):
                    retried = True
                    candidates.insert(0, model)
                elif not unavailable:
                    raise ValueError(reason) from None
            finally:
                if self.active is not client:
                    await self._close(client)
            if candidates and candidates[0] == model:
                await asyncio.sleep(0.25)
        raise ValueError("所选引擎没有可用的候选模型，请检查模型权限。")

    @staticmethod
    async def _close(client, timeout=2):
        with suppress(Exception):
            async with asyncio.timeout(timeout):
                await client.close()

    async def close(self):
        client, self.active = self.active, None
        if client is not None:
            if self.closing is None:
                await self._close(client)
            else:
                self.closing.append(asyncio.create_task(self._close(client, timeout=5)))

    @property
    def max_fps(self):
        return self.active.max_fps

    @property
    def audio_out_rate(self):
        return int(getattr(self.active, "audio_out_rate", 24_000))

    async def send_audio(self, pcm: bytes, rate: int):
        return await self.active.send_audio(pcm, rate)

    async def send_frame(self, *args, **kwargs):
        return await self.active.send_frame(*args, **kwargs)

    async def send_text(self, *args, **kwargs):
        return await self.active.send_text(*args, **kwargs)

    async def send_tool_result(self, *args, **kwargs):
        return await self.active.send_tool_result(*args, **kwargs)

    async def cancel_response(self):
        if self.active is not None and hasattr(self.active, "cancel_response"):
            return await self.active.cancel_response()
        return None

    async def compact(self, *args, **kwargs):
        if self.active is not None and hasattr(self.active, "compact"):
            return await self.active.compact(*args, **kwargs)
        return 0

    def events(self):
        return self.active.events()


async def probe(settings, engine):
    from .live.desktop import ACT, FINISH

    if not isinstance(engine, str) or engine not in ENGINES:
        raise ValueError("请选择支持的实时引擎。")
    connection = DesktopRealtime(settings, engine)
    start = time.perf_counter()
    try:
        await connection.connect("Connection check only. Do not generate a response.", [ACT, FINISH])
        return {"ok": True, "engine": engine, "model": connection.active.model,
                "elapsed_ms": round((time.perf_counter() - start) * 1000)}
    finally:
        await connection.close()
