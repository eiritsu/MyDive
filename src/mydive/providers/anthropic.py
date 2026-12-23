"""Anthropic Messages API (streaming SSE) over httpx."""

from __future__ import annotations

from typing import AsyncIterator, Sequence

from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec

API_VERSION = "2023-06-01"


_ANTHROPIC_THINK_BUDGETS = {"minimal": 1024, "low": 1024, "medium": 2048, "high": 4096}


def build_payload(
    model: str,
    messages: list[Message],
    images: Sequence[Frame],
    max_tokens: int | None,
    reasoning_effort: str = "",
    *,
    upstream_max_output: int = 0,
) -> dict:
    system = "\n\n".join(m.content for m in messages if m.role == "system")
    convo: list[dict] = []
    for m in messages:
        if m.role == "system":
            continue
        convo.append({"role": m.role, "content": [{"type": "text", "text": m.content}]})
    if images:
        if not convo or convo[-1]["role"] != "user":
            convo.append({"role": "user", "content": []})
        blocks = [
            {"type": "image", "source": {"type": "base64", "media_type": f.mime, "data": f.b64()}} for f in images
        ]
        # Images before the text of the last user turn, as Anthropic recommends.
        convo[-1]["content"] = blocks + convo[-1]["content"]
    base_max = int(max_tokens) if (max_tokens is not None and max_tokens > 0) else (upstream_max_output or 8192)
    budget = _ANTHROPIC_THINK_BUDGETS.get(reasoning_effort.strip().lower(), 0)
    effective_max = max(base_max, budget + base_max) if budget else base_max
    if upstream_max_output > 0:
        effective_max = min(effective_max, upstream_max_output)
        if budget >= effective_max:
            budget = max(0, effective_max - 512)
    payload: dict = {"model": model, "max_tokens": effective_max, "messages": convo, "stream": True}
    if budget >= 1024:
        payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
    if system:
        payload["system"] = system
    return payload


class AnthropicProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        *,
        use_bearer: bool = False,
        extra_headers: dict[str, str] | None = None,
        vendor: str = "anthropic",
        reasoning_effort: str = "",
    ):
        self.model = model
        self.name = f"{vendor}:{model}"
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self.use_bearer = use_bearer
        self.extra_headers = dict(extra_headers or {})
        self.reasoning_effort = reasoning_effort.strip().lower()
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        from ..model_meta import get_provider_metadata, supports_reasoning

        if not self._key:
            raise ProviderError("no Anthropic API key or OAuth token configured")
        self.timing = StreamTiming()
        headers = {"anthropic-version": API_VERSION, "content-type": "application/json"}
        if self.use_bearer:
            headers["authorization"] = f"Bearer {self._key}"
            headers.setdefault("anthropic-beta", "oauth-2025-04-20")
        else:
            headers["x-api-key"] = self._key
        headers.update(self.extra_headers)
        meta = get_provider_metadata(self)
        effort = self.reasoning_effort if supports_reasoning(self) else ""
        payload = build_payload(
            self.model,
            messages,
            images,
            max_tokens,
            effort,
            upstream_max_output=meta.max_output_tokens if meta is not None else 0,
        )
        last_block_idx = None
        last_ended_nl = True
        saw_block_boundary = False
        async for ev in sse_json(
            f"{self.base_url}/messages", headers=headers, payload=payload, timing=self.timing, base_url=self.base_url
        ):
            kind = ev.get("type")
            if kind in ("content_block_start", "content_block_stop"):
                if last_block_idx is not None:
                    saw_block_boundary = True
            elif kind == "content_block_delta":
                delta = ev.get("delta")
                if not isinstance(delta, dict):
                    raise ProviderError("Anthropic sent an invalid content block delta")
                if delta.get("type") != "text_delta":
                    if last_block_idx is not None:
                        saw_block_boundary = True
                    continue
                text = delta.get("text")
                if not isinstance(text, str):
                    raise ProviderError("Anthropic sent an invalid content block delta")
                if text:
                    self.timing.mark_token()
                    idx = ev.get("index")
                    if (
                        last_block_idx is not None
                        and (saw_block_boundary or idx != last_block_idx)
                        and not last_ended_nl
                        and not text.startswith(("\n", "\r"))
                    ):
                        yield "\n"
                    last_block_idx = idx
                    saw_block_boundary = False
                    last_ended_nl = text.endswith(("\n", "\r"))
                    yield text
            elif kind == "message_start":
                usage = ev.get("message", {}).get("usage", {})
                self.timing.input_tokens = usage.get("input_tokens")
            elif kind == "message_delta":
                self.timing.output_tokens = ev.get("usage", {}).get("output_tokens")
            elif kind == "error":
                raise ProviderError(f"Anthropic error: {ev.get('error', {}).get('type', 'unknown')}")
            elif kind == "message_stop":
                self.timing.mark_done()
                return
        raise ProviderError("Anthropic stream ended before message_stop")


def create(model: str, config) -> AnthropicProvider:
    return AnthropicProvider(
        model,
        config.api_key("anthropic"),
        config.base_url("anthropic"),
        reasoning_effort=getattr(config, "reasoning_effort", ""),
    )
