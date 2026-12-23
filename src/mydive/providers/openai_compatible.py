"""OpenAI-compatible Chat Completions streaming: Ollama, LM Studio, vLLM, any
server that speaks /v1/chat/completions. OpenRouter subclasses this."""

from __future__ import annotations

from typing import AsyncIterator, Sequence
from urllib.parse import urlsplit

from ..commands import model_space
from ..config import _is_loopback
from ..redact import redact_provider_text
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec

OLLAMA_PORT = 11434
# Thinking off on Ollama. /v1/chat/completions reads `reasoning_effort`
# ("none" turns thinking off; GPT-OSS maps it to "low"); the native /api/chat
# reads `think`. Ollama ignores fields it does not know, so both are sent and
# whichever this Ollama version reads takes effect.
OLLAMA_THINK_OFF = {"reasoning_effort": "none", "think": False}


def build_payload(model: str, messages: list[Message], images: Sequence[Frame], max_tokens: int | None) -> dict:
    out: list[dict] = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "content": ""})
        text = out[-1]["content"]
        parts: list[dict] = [{"type": "image_url", "image_url": {"url": f.data_url(), "detail": "auto"}} for f in images]
        if text:
            parts.append({"type": "text", "text": text})
        out[-1]["content"] = parts
    payload: dict = {
        "model": model,
        "messages": out,
        "stream": True,
        "temperature": 0.2,
        "stream_options": {"include_usage": True},
    }
    if max_tokens is not None and max_tokens > 0:
        payload["max_tokens"] = int(max_tokens)
    return payload


class OpenAICompatibleProvider:
    supports_images = True
    supports_audio_in = False
    vendor = "openai-compatible"

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        vendor: str | None = None,
        think_off: bool = False,
        reasoning_effort: str = "",
    ):
        if vendor:
            self.vendor = vendor
        # Ollama thinking models spend seconds thinking before the first
        # command line; off unless config keeps it on (is_ollama, create).
        self.think_off = think_off
        # Config reasoning_effort, only from create() below: the OpenRouter,
        # DeepSeek and Vercel subclasses build their own and never send it.
        self.reasoning_effort = reasoning_effort.strip()
        self.model = model
        self.name = f"{self.vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.timing = StreamTiming()
        self.coordinate_space = model_space(model)

    def headers(self) -> dict[str, str]:
        h = {"content-type": "application/json"}
        if self._key:
            h["authorization"] = f"Bearer {self._key}"
        return h

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int | None) -> dict:
        from ..model_meta import get_provider_metadata, supports_parameter, supports_reasoning

        meta = get_provider_metadata(self)
        eff_max = max_tokens
        if eff_max is not None and meta is not None and meta.max_output_tokens > 0:
            eff_max = min(int(eff_max), meta.max_output_tokens)
        p = build_payload(self.model, messages, images, eff_max)
        if not supports_parameter(self, "temperature"):
            p.pop("temperature", None)
        elif meta is not None and meta.default_temperature is not None:
            p["temperature"] = meta.default_temperature
        effort = self.reasoning_effort.lower()
        if supports_reasoning(self):
            is_minimax = self.vendor == "minimax" or "minimax" in self.model.lower()
            if self.think_off or effort == "none":
                if "deepseek" in self.model.lower():
                    p["thinking"] = {"type": "disabled"}
                elif self.think_off:
                    p.update(OLLAMA_THINK_OFF)
                elif not is_minimax:
                    p["reasoning_effort"] = "none"
                    p["enable_thinking"] = False
            elif effort in ("minimal", "low"):
                p["reasoning_effort"] = effort
            elif effort in ("medium", "high"):
                p["reasoning_effort"] = effort
                if "deepseek" in self.model.lower():
                    p["thinking"] = {"type": "enabled"}
        return p

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        if not self.base_url:
            raise ProviderError(f"no base URL for {self.vendor}")
        self.timing = StreamTiming()
        body = self.payload(messages, images, max_tokens)
        retried = False
        while True:
            yielded = False
            saw_text = False
            last_ended_nl = True
            saw_reasoning_since = False
            try:
                async for ev in sse_json(
                    f"{self.base_url}/chat/completions",
                    headers=self.headers(),
                    payload=body,
                    timing=self.timing,
                    base_url=self.base_url,
                ):
                    if "error" in ev:
                        err = ev["error"]
                        msg = err.get("message", "") if isinstance(err, dict) else str(err)
                        raise ProviderError(f"{self.vendor} error: {redact_provider_text(msg)[:200]}")
                    for choice in ev.get("choices") or []:
                        delta = choice.get("delta") or {}
                        text = delta.get("content")
                        if text:
                            yielded = True
                            self.timing.mark_token()
                            if (
                                saw_text
                                and saw_reasoning_since
                                and not last_ended_nl
                                and not text.startswith(("\n", "\r"))
                            ):
                                yield "\n"
                            saw_text = True
                            saw_reasoning_since = False
                            last_ended_nl = text.endswith(("\n", "\r"))
                            yield text
                        elif delta.get("reasoning_content") or delta.get("reasoning"):
                            if saw_text:
                                saw_reasoning_since = True
                            # Keepalive heartbeat while the upstream reasoning model is actively thinking,
                            # so Brain._turn never falsely times out a healthy reasoning stream.
                            yield ""
                    usage = ev.get("usage")
                    if usage:
                        self.timing.input_tokens = usage.get("prompt_tokens")
                        self.timing.output_tokens = usage.get("completion_tokens")
                self.timing.mark_done()
                return
            except ProviderError as exc:
                if not yielded and not retried and str(exc).startswith("HTTP 400 from "):
                    stripped = any(body.pop(k, None) is not None for k in ("reasoning_effort", "thinking", "enable_thinking", "think"))
                    if stripped:
                        retried = True
                        self.timing = StreamTiming()
                        continue
                raise


def is_ollama(vendor: str, base_url: str) -> bool:
    """The `ollama:` spec, or any compatible spec at Ollama's port on this Mac."""
    if vendor == "ollama":
        return True
    try:
        parts = urlsplit(base_url)
        return parts.port == OLLAMA_PORT and _is_loopback(parts.hostname)
    except ValueError:
        return False


def create(model: str, config, vendor: str = "openai-compatible") -> OpenAICompatibleProvider:
    key_vendor = vendor if vendor in config.key_envs else "openai-compatible"
    base_url = config.base_url(vendor)
    think_off = is_ollama(vendor, base_url) and not config.ollama_think(model)
    return OpenAICompatibleProvider(
        model,
        config.api_key(key_vendor),
        base_url,
        vendor=vendor,
        think_off=think_off,
        reasoning_effort=config.reasoning_effort,
    )
