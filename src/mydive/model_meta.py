"""Unified upstream model metadata parsing and adaptive parameter resolution.

Preserves all capability & limit metadata returned by upstream `/models` endpoints
(OpenAI / OpenRouter / Vercel AI Gateway / Google Gemini / Anthropic / OneAPI /
NewAPI / vLLM / Ollama / LiteLLM) and adapts request parameters (`max_tokens`,
multimodal inputs, reasoning/thinking flags, temperature) dynamically instead of
using arbitrary hardcoded caps like `max_tokens=360`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


def _pos_int(val: Any) -> int:
    try:
        n = int(val)
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


def _str_list(val: Any) -> list[str]:
    if not isinstance(val, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in val:
        s = str(item or "").strip().lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


@dataclass
class ModelMetadata:
    id: str = ""
    context_length: int = 0
    max_output_tokens: int = 0
    input_modalities: list[str] = field(default_factory=list)
    output_modalities: list[str] = field(default_factory=list)
    supports_images: bool | None = None
    supports_audio_in: bool | None = None
    supports_video_in: bool | None = None
    supports_tools: bool | None = None
    supports_reasoning: bool | None = None
    supported_parameters: list[str] = field(default_factory=list)
    supported_endpoint_types: list[str] = field(default_factory=list)
    default_temperature: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v not in (None, "", [], 0)}

    @classmethod
    def from_dict(cls, raw: Any, model_id: str = "") -> "ModelMetadata":
        if not isinstance(raw, dict):
            return cls(id=model_id)
        temp = raw.get("default_temperature")
        try:
            temp_f = float(temp) if temp is not None else None
        except (TypeError, ValueError):
            temp_f = None
        return cls(
            id=str(raw.get("id") or model_id),
            context_length=_pos_int(raw.get("context_length")),
            max_output_tokens=_pos_int(raw.get("max_output_tokens")),
            input_modalities=_str_list(raw.get("input_modalities")),
            output_modalities=_str_list(raw.get("output_modalities")),
            supports_images=raw.get("supports_images") if isinstance(raw.get("supports_images"), bool) else None,
            supports_audio_in=raw.get("supports_audio_in") if isinstance(raw.get("supports_audio_in"), bool) else None,
            supports_video_in=raw.get("supports_video_in") if isinstance(raw.get("supports_video_in"), bool) else None,
            supports_tools=raw.get("supports_tools") if isinstance(raw.get("supports_tools"), bool) else None,
            supports_reasoning=(
                raw.get("supports_reasoning") if isinstance(raw.get("supports_reasoning"), bool) else None
            ),
            supported_parameters=_str_list(raw.get("supported_parameters")),
            supported_endpoint_types=_str_list(raw.get("supported_endpoint_types")),
            default_temperature=temp_f,
        )


def parse_upstream_model_entry(entry: dict[str, Any], protocol: str = "") -> ModelMetadata:
    """Extract normalized `ModelMetadata` from any upstream `/models` item."""
    mid = str(entry.get("id") or entry.get("name") or "").removeprefix("models/").strip()
    arch = entry.get("architecture") if isinstance(entry.get("architecture"), dict) else {}
    mods = entry.get("modalities") if isinstance(entry.get("modalities"), dict) else {}
    caps = entry.get("capabilities") if isinstance(entry.get("capabilities"), dict) else {}
    top_prov = entry.get("top_provider") if isinstance(entry.get("top_provider"), dict) else {}
    limits = entry.get("limits") if isinstance(entry.get("limits"), dict) else {}
    tags = _str_list(entry.get("tags"))

    context_length = (
        _pos_int(entry.get("context_length"))
        or _pos_int(entry.get("context_window"))
        or _pos_int(entry.get("inputTokenLimit"))
        or _pos_int(entry.get("max_input_tokens"))
        or _pos_int(entry.get("max_context_length"))
        or _pos_int(top_prov.get("context_length"))
        or _pos_int(limits.get("context"))
        or _pos_int(limits.get("input_tokens"))
    )
    max_output_tokens = (
        _pos_int(entry.get("max_output_tokens"))
        or _pos_int(entry.get("max_completion_tokens"))
        or _pos_int(entry.get("outputTokenLimit"))
        or _pos_int(entry.get("max_tokens"))
        or _pos_int(top_prov.get("max_completion_tokens"))
        or _pos_int(top_prov.get("max_output_tokens"))
        or _pos_int(limits.get("output"))
        or _pos_int(limits.get("max_output_tokens"))
    )

    in_mods = _str_list(arch.get("input_modalities") or mods.get("input") or entry.get("input_modalities"))
    out_mods = _str_list(arch.get("output_modalities") or mods.get("output") or entry.get("output_modalities"))
    supported_params = _str_list(entry.get("supported_parameters") or entry.get("supportedParameters"))
    endpoint_types = _str_list(entry.get("supported_endpoint_types") or entry.get("supportedGenerationMethods"))

    supports_images: bool | None = None
    if isinstance(caps.get("vision"), bool):
        supports_images = caps["vision"]
    elif isinstance(entry.get("vision"), bool):
        supports_images = entry["vision"]
    elif "vision" in tags or "image" in in_mods:
        supports_images = True
    elif in_mods:
        supports_images = False

    supports_audio_in: bool | None = None
    if isinstance(caps.get("audio"), bool):
        supports_audio_in = caps["audio"]
    elif "audio" in in_mods or "audio" in tags:
        supports_audio_in = True
    elif in_mods:
        supports_audio_in = False

    supports_video_in: bool | None = None
    if isinstance(caps.get("video"), bool):
        supports_video_in = caps["video"]
    elif "video" in in_mods or "video" in tags:
        supports_video_in = True
    elif in_mods:
        supports_video_in = False

    supports_tools: bool | None = None
    if isinstance(caps.get("tools"), bool):
        supports_tools = caps["tools"]
    elif isinstance(caps.get("function_calling"), bool):
        supports_tools = caps["function_calling"]
    elif isinstance(entry.get("tools"), bool):
        supports_tools = entry["tools"]
    elif "tool-use" in tags or "tools" in supported_params or "tool_choice" in supported_params:
        supports_tools = True
    elif supported_params:
        supports_tools = False

    supports_reasoning: bool | None = None
    if isinstance(caps.get("reasoning"), bool):
        supports_reasoning = caps["reasoning"]
    elif isinstance(caps.get("thinking"), bool):
        supports_reasoning = caps["thinking"]
    elif isinstance(entry.get("reasoning"), bool):
        supports_reasoning = entry["reasoning"]
    elif any(k in supported_params for k in ("reasoning", "reasoning_effort", "include_reasoning", "thinking")):
        supports_reasoning = True
    elif "reasoning" in tags or "thinking" in tags:
        supports_reasoning = True
    elif supported_params:
        supports_reasoning = False

    temp = entry.get("temperature") if entry.get("temperature") is not None else entry.get("default_temperature")
    try:
        default_temp = float(temp) if temp is not None else None
    except (TypeError, ValueError):
        default_temp = None

    return ModelMetadata(
        id=mid,
        context_length=context_length,
        max_output_tokens=max_output_tokens,
        input_modalities=in_mods,
        output_modalities=out_mods,
        supports_images=supports_images,
        supports_audio_in=supports_audio_in,
        supports_video_in=supports_video_in,
        supports_tools=supports_tools,
        supports_reasoning=supports_reasoning,
        supported_parameters=supported_params,
        supported_endpoint_types=endpoint_types,
        default_temperature=default_temp,
    )


def apply_metadata(provider: Any, meta: ModelMetadata | None) -> Any:
    """Attach `ModelMetadata` to a provider and sync multimodal capability flags."""
    if provider is None or meta is None:
        return provider
    setattr(provider, "metadata", meta)
    if meta.supports_images is not None:
        try:
            setattr(provider, "supports_images", bool(meta.supports_images))
        except Exception:
            pass
    if meta.supports_audio_in is not None:
        try:
            setattr(provider, "supports_audio_in", bool(meta.supports_audio_in))
        except Exception:
            pass
    return provider


def get_provider_metadata(provider: Any) -> ModelMetadata | None:
    meta = getattr(provider, "metadata", None)
    if isinstance(meta, ModelMetadata):
        return meta
    if isinstance(meta, dict):
        return ModelMetadata.from_dict(meta, model_id=str(getattr(provider, "model", "") or ""))
    return None


def supports_images(provider: Any) -> bool:
    meta = get_provider_metadata(provider)
    if meta is not None and meta.supports_images is not None:
        return bool(meta.supports_images)
    return bool(getattr(provider, "supports_images", False))


def supports_reasoning(provider: Any) -> bool:
    meta = get_provider_metadata(provider)
    if meta is not None and meta.supports_reasoning is not None:
        return bool(meta.supports_reasoning)
    return True


def supports_parameter(provider: Any, param: str) -> bool:
    """True unless upstream metadata explicitly published `supported_parameters` without `param`."""
    meta = get_provider_metadata(provider)
    if meta is None or not meta.supported_parameters:
        return True
    return param.strip().lower() in meta.supported_parameters


def _requires_explicit_max_tokens(provider: Any) -> bool:
    """Anthropic Messages API requires `max_tokens` in every request; OpenAI/Gemini allow omitting it."""
    cls_name = type(provider).__name__.lower()
    if "anthropic" in cls_name:
        return True
    name = str(getattr(provider, "name", "") or "").lower()
    return name.startswith(("anthropic:", "claude:"))


def resolve_max_tokens(
    provider: Any,
    *,
    role: str = "planner",
    requested: int | None = None,
) -> int | None:
    """Resolve output token limit strictly from upstream model metadata.

    - When upstream metadata declares `max_output_tokens`, adapt to it (never
      exceeding the model's limit and never artificially choking reasoning models
      to tiny hardcoded numbers like 360).
    - When upstream does NOT declare `max_output_tokens`:
      - For protocols where `max_tokens` is optional (OpenAI Chat / Responses /
        Google Gemini / OpenAI-compatible), return `None` so the upstream model
        uses its native output limit without truncation.
      - For protocols where `max_tokens` is mandatory (Anthropic), return a
        generous limit appropriate for the model/role.
    """
    meta = get_provider_metadata(provider)
    upstream_max = meta.max_output_tokens if meta is not None else 0

    if upstream_max > 0:
        # Honor upstream model's declared output cap; for auxiliary JSON/summary roles,
        # avoid asking for absurdly huge 128k budgets while still giving full headroom
        # for reasoning + structured output.
        role_ceiling = {
            "intent": 4096,
            "decider": 2048,
            "synthesis": 8192,
            "planner": 8192,
        }.get(role, 8192)
        if requested is not None and requested > 0:
            return min(upstream_max, max(int(requested), min(upstream_max, role_ceiling)))
        return min(upstream_max, role_ceiling)

    if _requires_explicit_max_tokens(provider):
        base = {
            "intent": 4096,
            "decider": 2048,
            "synthesis": 8192,
            "planner": 8192,
        }.get(role, 8192)
        if requested is not None and requested > 0:
            return max(base, int(requested))
        return base

    # Upstream didn't specify a limit and the protocol allows omitting max_tokens:
    # let the upstream model use its own native default instead of artificially truncating.
    return None
