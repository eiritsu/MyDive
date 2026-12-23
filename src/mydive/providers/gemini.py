"""Google Gemini `streamGenerateContent` (SSE) over httpx."""

from __future__ import annotations

import re
from typing import AsyncIterator, Sequence

from ..redact import redact_provider_text
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec


def default_thinking(model: str) -> dict | None:
    """Lowest-latency thinking setting for a control loop.

    Gemini 2.x Flash takes `thinkingBudget: 0`; Gemini 3.x Flash (except 3.8)
    uses `thinkingLevel: minimal`; Gemini 4 models and `gemini-3.8-flash`
    reject `minimal` and support `low` as their lowest level. Gemini 2/3 Pro
    models keep defaults.
    """
    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", model)
    major = int(m.group(1)) if m else 2
    minor = int(m.group(2)) if m and m.group(2) is not None else 0
    if major >= 4:
        if any(tag in model for tag in ("live", "image", "tts", "embedding", "decision")):
            return None
        return {"thinkingLevel": "low"}
    if "flash" not in model:
        return None
    if major < 3:
        return {"thinkingBudget": 0}
    if major == 3 and minor >= 8:
        return {"thinkingLevel": "low"}
    return {"thinkingLevel": "minimal"}


def build_payload(messages: list[Message], images: Sequence[Frame], max_tokens: int | None, thinking: dict | None) -> dict:
    system = "\n\n".join(m.content for m in messages if m.role == "system")
    contents: list[dict] = []
    for m in messages:
        if m.role == "system":
            continue
        role = "model" if m.role == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": m.content}]})
    if images:
        if not contents or contents[-1]["role"] != "user":
            contents.append({"role": "user", "parts": []})
        parts = [{"inline_data": {"mime_type": f.mime, "data": f.b64()}} for f in images]
        contents[-1]["parts"] = parts + contents[-1]["parts"]
    gen: dict = {"temperature": 0.2}
    if max_tokens is not None and max_tokens > 0:
        gen["maxOutputTokens"] = int(max_tokens)
    if thinking:
        gen["thinkingConfig"] = dict(thinking)
    payload: dict = {"contents": contents, "generationConfig": gen}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    return payload


def _drop_thinking_for_retry(payload: dict, exc: ProviderError) -> bool:
    """Retry a bad request once, reusing the frames encoded for this turn."""
    # Only the prefix comes from the HTTP status. The error body or an SSE
    # error on a successful response can also mention "HTTP 400".
    if not str(exc).startswith("HTTP 400 from "):
        return False
    return payload["generationConfig"].pop("thinkingConfig", None) is not None


def thinking_for_effort(model: str, reasoning_effort: str) -> dict | None:
    effort = reasoning_effort.strip().lower()
    if not effort:
        return default_thinking(model)
    if effort == "none":
        return {"thinkingBudget": 0}
    if effort in ("minimal", "low", "medium", "high"):
        return {"thinkingLevel": effort}
    return default_thinking(model)


class GeminiProvider:
    supports_images = True
    supports_audio_in = True  # via inline audio parts; the MVP streams text only
    # Gemini writes points on a 0-1000 grid whatever the prompt asks; the brain
    # converts them to the frame's pixels (commands.grid_to_frame).
    coordinate_space = "norm1000"

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        thinking: dict | None | str = "auto",
        *,
        use_bearer: bool = False,
        vendor: str = "gemini",
        reasoning_effort: str = "",
    ):
        self.model = model.removeprefix("models/")
        self.name = f"{vendor}:{self.model}"
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self.use_bearer = use_bearer
        if thinking == "auto":
            self.thinking = thinking_for_effort(self.model, reasoning_effort)
        else:
            self.thinking = thinking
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
            raise ProviderError("no Gemini API key or OAuth token configured")
        url = f"{self.base_url}/models/{self.model}:streamGenerateContent?alt=sse"
        headers = {"content-type": "application/json"}
        if self.use_bearer:
            headers["authorization"] = f"Bearer {self._key}"
        else:
            headers["x-goog-api-key"] = self._key
        self.timing = StreamTiming()
        meta = get_provider_metadata(self)
        eff_max = max_tokens
        if eff_max is not None and meta is not None and meta.max_output_tokens > 0:
            eff_max = min(int(eff_max), meta.max_output_tokens)
        thinking = self.thinking if supports_reasoning(self) else None
        payload = build_payload(messages, images, eff_max, thinking)
        retried = False
        while True:
            yielded = False
            saw_text = False
            last_ended_nl = True
            saw_non_text_since = False
            try:
                async for ev in sse_json(
                    url, headers=headers, payload=payload, timing=self.timing, base_url=self.base_url
                ):
                    if "error" in ev:
                        err = ev["error"] if isinstance(ev["error"], dict) else {}
                        status = err.get("status", "unknown")
                        detail = redact_provider_text(str(err.get("message") or ""))[:200]
                        raise ProviderError(f"Gemini error: {status}" + (f": {detail}" if detail else ""))
                    for cand in ev.get("candidates", []):
                        parts = cand.get("content", {}).get("parts", [])
                        emitted_in_cand = False
                        for part in parts:
                            text = part.get("text")
                            if text and not part.get("thought"):
                                self.timing.mark_token()
                                if (
                                    saw_text
                                    and (saw_non_text_since or emitted_in_cand)
                                    and not last_ended_nl
                                    and not text.startswith(("\n", "\r"))
                                ):
                                    yield "\n"
                                # Any output rules out retrying the first request.
                                # Only a nonblank reply confirms the fallback.
                                if not yielded:
                                    yielded = not retried or not text.isspace()
                                saw_text = True
                                saw_non_text_since = False
                                emitted_in_cand = True
                                last_ended_nl = text.endswith(("\n", "\r"))
                                yield text
                            elif saw_text:
                                saw_non_text_since = True
                    usage = ev.get("usageMetadata")
                    if usage:
                        self.timing.input_tokens = usage.get("promptTokenCount")
                        self.timing.output_tokens = usage.get("candidatesTokenCount")
            except ProviderError as exc:
                if not yielded and _drop_thinking_for_retry(payload, exc):
                    retried = True
                    self.timing = StreamTiming()
                    continue
                raise
            if retried and yielded:
                self.thinking = None
            self.timing.mark_done()
            return


def create(model: str, config) -> GeminiProvider:
    return GeminiProvider(
        model,
        config.api_key("gemini"),
        config.base_url("gemini"),
        reasoning_effort=getattr(config, "reasoning_effort", ""),
    )
