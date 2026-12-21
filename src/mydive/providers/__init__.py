"""Provider registry: "vendor:model", "sub:<id>:<model>", "channel:<id>:<model>"."""

from __future__ import annotations

import importlib
import inspect
from typing import Any

from ..channels import create_channel_provider
from ..config import Config, split_spec
from ..subscriptions import create_subscription_provider
from .base import Frame, Message, Provider, ProviderError, StreamTiming, ToolSpec

__all__ = ["get_provider", "VENDORS", "Provider", "Message", "Frame", "ToolSpec", "StreamTiming", "ProviderError"]

SUBSCRIPTION_VENDORS = frozenset({"codex", "google-ai-ultra", "xai", "claude-oauth"})

# vendor alias -> module name inside mydive.providers
VENDORS: dict[str, str] = {
    "openai": "openai_responses",
    "openai-responses": "openai_responses",
    "openai-realtime": "openai_realtime",
    "realtime": "openai_realtime",
    "anthropic": "anthropic",
    "claude": "anthropic",
    "gemini": "gemini",
    "google": "gemini",
    "gemini-live": "gemini_live",
    "gemini-computer-use": "gemini_computer_use",
    "openrouter": "openrouter",
    "minimax": "openai_compatible",
    "deepseek": "deepseek",
    "dashscope": "openai_compatible",
    "zhipu": "openai_compatible",
    "moonshot": "openai_compatible",
    "siliconflow": "openai_compatible",
    "volcengine": "openai_compatible",
    "vercel": "vercel",
    "openai-compatible": "openai_compatible",
    "ollama": "openai_compatible",
    "lmstudio": "openai_compatible",
    "vllm": "openai_compatible",
    "chatgpt": "chatgpt",
    "fake": "fake",
}


def instantiate(module: Any, suffix: str, rest: str, config: Config, **extra: Any) -> Any:
    """Call module.create(rest, config) or fall back to a `*<suffix>` class."""
    create = getattr(module, "create", None)
    if callable(create):
        return create(rest, config, **extra) if extra else create(rest, config)
    for _, cls in inspect.getmembers(module, inspect.isclass):
        if cls.__module__ == module.__name__ and cls.__name__.endswith(suffix):
            params = inspect.signature(cls).parameters
            kwargs: dict[str, Any] = {}
            if "model" in params:
                kwargs["model"] = rest
            if "config" in params:
                kwargs["config"] = config
            kwargs.update({k: v for k, v in extra.items() if k in params})
            return cls(**kwargs)
    raise ValueError(f"{module.__name__} has no create() or *{suffix} class")


def get_provider(spec: str, config: Config | None = None) -> Provider:
    config = config or Config()
    vendor, model = split_spec(spec)
    if vendor == "channel":
        return create_channel_provider(model, config)
    if vendor == "sub":
        return create_subscription_provider(model, config)
    if vendor in SUBSCRIPTION_VENDORS:
        return create_subscription_provider(model, config, kind_hint=vendor)
    mod_name = VENDORS.get(vendor)
    if mod_name is None:
        known = sorted({*VENDORS, "channel", "sub", *SUBSCRIPTION_VENDORS})
        raise ValueError(f"unknown provider vendor {vendor!r}; known: {', '.join(known)}")
    if not model and vendor not in ("fake", "chatgpt"):
        raise ValueError(f"provider spec {spec!r} needs a model, e.g. {vendor}:<model>")
    try:
        module = importlib.import_module(f"{__name__}.{mod_name}")
    except ModuleNotFoundError as exc:
        raise ValueError(f"provider {vendor!r} is not available in this build ({exc.name})") from exc
    extra = {"vendor": vendor} if mod_name == "openai_compatible" else {}
    provider = instantiate(module, "Provider", model, config, **extra)
    if getattr(provider, "metadata", None) is None and vendor in ("openrouter", "vercel"):
        from ..catalog import lookup_cached_metadata
        from ..model_meta import apply_metadata

        apply_metadata(provider, lookup_cached_metadata(vendor, model, config))
    return provider
