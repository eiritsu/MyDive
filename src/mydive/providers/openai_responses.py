"""Stream text commands from the OpenAI Responses SSE endpoint."""

import base64
import json
import os
from dataclasses import asdict

import httpx

from ._http import _safe_error_text
from .base import Frame, Message, ProviderError, StreamTiming


def image_part(frame: Frame):
    data = base64.b64encode(frame.jpeg).decode("ascii")
    return {"type": "input_image", "image_url": "data:image/jpeg;base64," + data, "detail": "high"}


def inputs(messages, images):
    items = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not items or items[-1]["role"] != "user":
            items.append({"role": "user", "content": ""})
        text = items[-1]["content"]
        parts = [{"type": "input_text", "text": text}] if text else []
        items[-1]["content"] = parts + [image_part(f) for f in images]
    return items


class OpenAIResponses:
    supports_images = True
    supports_audio_in = False

    def __init__(
        self,
        model="gpt-5.4",
        *,
        api_key=None,
        base_url="https://api.openai.com/v1",
        vendor="openai",
        reasoning_effort: str = "",
        extra_headers: dict[str, str] | None = None,
    ):
        self.model = model
        self.name = f"{vendor}:{model}"
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.vendor = vendor
        self.reasoning_effort = reasoning_effort.strip().lower()
        self.extra_headers = dict(extra_headers or {})

    async def stream(self, messages: list[Message], *, images=(), tools=(), max_tokens: int | None = None):
        from ..model_meta import get_provider_metadata, supports_reasoning

        self.timing = StreamTiming()
        meta = get_provider_metadata(self)
        eff_max = max_tokens
        if eff_max is not None and meta is not None and meta.max_output_tokens > 0:
            eff_max = min(int(eff_max), meta.max_output_tokens)
        is_codex_backend = "chatgpt.com/backend-api" in self.base_url
        if is_codex_backend:
            sys_parts = [str(m.content) for m in messages if m.role == "system" and m.content]
            non_sys = [m for m in messages if m.role != "system"]
            body: dict = {
                "model": self.model,
                "instructions": "\n\n".join(sys_parts) or "You are a helpful assistant.",
                "input": inputs(non_sys, images),
                "stream": True,
                "store": False,
            }
        else:
            body = {
                "model": self.model,
                "input": inputs(messages, images),
                "stream": True,
                "store": False,
            }
        if eff_max is not None and eff_max > 0 and not is_codex_backend:
            body["max_output_tokens"] = int(eff_max)
        if supports_reasoning(self) and self.reasoning_effort in ("none", "minimal", "low", "medium", "high"):
            body["reasoning"] = {"effort": self.reasoning_effort}
        if tools:
            body["tools"] = [{"type": "function", **asdict(t)} for t in tools]
        key = self.api_key or (os.environ.get("OPENAI_API_KEY") if self.vendor == "openai" else None)
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        if self.extra_headers:
            headers.update(self.extra_headers)
        async with httpx.AsyncClient(timeout=60, trust_env=True) as client:
            retried = False
            while True:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/responses",
                    headers=headers,
                    json=body,
                ) as response:
                    self.timing.mark_headers()
                    host = httpx.URL(self.base_url).host
                    if not response.is_success:
                        if response.status_code == 400 and not retried and body.pop("reasoning", None) is not None:
                            retried = True
                            self.timing = StreamTiming()
                            continue
                        reason = _safe_error_text(await response.aread(), limit=200)
                        raise ProviderError(f"HTTP {response.status_code} from {host}" + (f": {reason}" if reason else ""))
                    saw_event = False
                    last_text_key: tuple | None = None
                    last_ended_nl = True
                    part_closed = False
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            self.timing.mark_done()
                            return
                        try:
                            event = json.loads(data)
                        except json.JSONDecodeError:
                            raise ProviderError(f"{host} sent a reply that is not valid JSON") from None
                        saw_event = True
                        kind = event.get("type") if isinstance(event, dict) else None
                        if kind == "response.output_text.delta":
                            delta = event.get("delta") or ""
                            if delta:
                                self.timing.mark_token()
                                key = (
                                    event.get("item_id"),
                                    event.get("output_index"),
                                    event.get("content_index"),
                                )
                                if (
                                    last_text_key is not None
                                    and (part_closed or key != last_text_key)
                                    and not last_ended_nl
                                    and not delta.startswith(("\n", "\r"))
                                ):
                                    yield "\n"
                                last_text_key = key
                                part_closed = False
                                last_ended_nl = delta.endswith(("\n", "\r"))
                                yield delta
                        elif kind in (
                            "response.output_text.done",
                            "response.content_part.done",
                            "response.output_item.done",
                        ):
                            if last_text_key is not None:
                                part_closed = True
                        elif kind == "response.completed":
                            self.timing.mark_done()
                            usage = event["response"].get("usage") or {}
                            self.timing.input_tokens = usage.get("input_tokens")
                            self.timing.output_tokens = usage.get("output_tokens")
                            return
                        elif kind in (
                            "error",
                            "response.failed",
                            "response.incomplete",
                            "response.refusal.done",
                        ):
                            raise ProviderError(f"OpenAI Responses: {kind}" + _event_reason(event))
                    if not saw_event:
                        kind = response.headers.get("content-type", "").split(";")[0] or "no content type"
                        raise ProviderError(f"{host} sent no stream events (reply type {kind})")
                    raise ProviderError("Responses stream ended prematurely")


def _event_reason(event: dict) -> str:
    """ ": <code>: <message>" of an error event, scrubbed, or ""."""
    err = event.get("error")
    if not isinstance(err, dict):
        response = event.get("response")
        err = response.get("error") or response.get("incomplete_details") if isinstance(response, dict) else None
    if not isinstance(err, dict):
        return ""
    text = _safe_error_text(json.dumps({"error": err}).encode(), limit=200)
    return f": {text}" if text else ""


def create(model, config):
    return OpenAIResponses(
        model,
        api_key=config.api_key("openai"),
        base_url=config.base_url("openai") or "https://api.openai.com/v1",
        reasoning_effort=getattr(config, "reasoning_effort", ""),
    )
