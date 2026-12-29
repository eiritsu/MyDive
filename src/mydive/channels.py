"""Custom provider channels: multi-protocol model fetching, selection and routing.

Supports 4 upstream protocols:
- openai-chat       (POST /chat/completions, GET /models)
- openai-responses  (POST /responses,        GET /models)
- google            (POST /models/{m}:streamGenerateContent?alt=sse, GET /models)
- anthropic         (POST /messages,         GET /models)

Stored in ~/.config/mydive/channels.json (shared with the macOS app).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PROTOCOLS = ("openai-chat", "openai-responses", "google", "anthropic")
ANTHROPIC_VERSION = "2023-06-01"


@dataclass
class CustomChannel:
    id: str
    name: str
    protocol: str = "openai-chat"
    base_url: str = ""
    api_key: str = ""
    fetched_models: list[str] = field(default_factory=list)
    selected_models: list[str] = field(default_factory=list)
    model_metadata: dict[str, dict[str, Any]] = field(default_factory=dict)
    enabled: bool = True

    def normalized_protocol(self) -> str:
        p = self.protocol.strip().lower()
        return p if p in PROTOCOLS else "openai-chat"


def channels_path() -> Path:
    return Path.home() / ".config" / "mydive" / "channels.json"


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", text.strip().lower()).strip("-")
    return slug or "channel"


def load_channels(path: Path | None = None) -> list[CustomChannel]:
    p = path or channels_path()
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("channels", raw) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    out: list[CustomChannel] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        raw_meta = row.get("model_metadata")
        meta_map: dict[str, dict[str, Any]] = {}
        if isinstance(raw_meta, dict):
            for mk, mv in raw_meta.items():
                if isinstance(mk, str) and isinstance(mv, dict):
                    meta_map[mk] = mv
        out.append(
            CustomChannel(
                id=str(row["id"]),
                name=str(row.get("name") or row["id"]),
                protocol=str(row.get("protocol") or "openai-chat"),
                base_url=str(row.get("base_url") or "").rstrip("/"),
                api_key=str(row.get("api_key") or ""),
                fetched_models=[str(m) for m in (row.get("fetched_models") or []) if m],
                selected_models=[str(m) for m in (row.get("selected_models") or []) if m],
                model_metadata=meta_map,
                enabled=bool(row.get("enabled", True)),
            )
        )
    return out


def save_channels(channels: list[CustomChannel], path: Path | None = None) -> None:
    p = path or channels_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"channels": [asdict(c) for c in channels]}
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def get_channel(channel_id: str, path: Path | None = None) -> CustomChannel | None:
    key = channel_id.strip().lower()
    for c in load_channels(path):
        if c.id.lower() == key or c.name.lower() == key:
            return c
    return None


def upsert_channel(channel: CustomChannel, path: Path | None = None) -> CustomChannel:
    if not channel.id.strip():
        channel.id = _slugify(channel.name)
    channel.base_url = channel.base_url.strip().rstrip("/")
    channel.protocol = channel.normalized_protocol()
    channels = load_channels(path)
    for i, existing in enumerate(channels):
        if existing.id == channel.id:
            channels[i] = channel
            save_channels(channels, path)
            return channel
    channels.append(channel)
    save_channels(channels, path)
    return channel


def remove_channel(channel_id: str, path: Path | None = None) -> bool:
    channels = load_channels(path)
    kept = [c for c in channels if c.id != channel_id]
    if len(kept) == len(channels):
        return False
    save_channels(kept, path)
    return True


def _parse_models_with_meta(protocol: str, body: Any) -> tuple[list[str], dict[str, dict[str, Any]]]:
    from .model_meta import parse_upstream_model_entry

    if not isinstance(body, dict):
        return [], {}
    ids: list[str] = []
    meta_map: dict[str, dict[str, Any]] = {}
    if protocol == "google":
        rows = body.get("models") or []
    else:
        rows = body.get("data") if isinstance(body.get("data"), list) else (body.get("models") or [])
    for item in rows or []:
        if isinstance(item, str) and item.strip():
            ids.append(item.strip())
        elif isinstance(item, dict):
            mid = item.get("id") or item.get("name")
            if mid:
                clean_id = str(mid).removeprefix("models/").strip()
                ids.append(clean_id)
                parsed = parse_upstream_model_entry(item, protocol=protocol)
                d = parsed.to_dict()
                if len(d) > 1:  # more than just id
                    meta_map[clean_id] = d
    return sorted(dict.fromkeys(ids)), meta_map


def _parse_models(protocol: str, body: Any) -> list[str]:
    ids, _ = _parse_models_with_meta(protocol, body)
    return ids


def fetch_upstream_models_with_meta(
    protocol: str,
    base_url: str,
    api_key: str = "",
    *,
    use_bearer: bool = False,
    timeout: float = 20.0,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Fetch available model IDs and full upstream metadata for any of the 4 protocols."""
    proto = protocol.strip().lower()
    url = f"{base_url.strip().rstrip('/')}/models"
    headers: dict[str, str] = {"accept": "application/json"}
    if proto == "anthropic":
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if api_key:
            if use_bearer:
                headers["authorization"] = f"Bearer {api_key}"
                headers["anthropic-beta"] = "oauth-2025-04-20"
            else:
                headers["x-api-key"] = api_key
    elif proto == "google":
        if api_key:
            if use_bearer:
                headers["authorization"] = f"Bearer {api_key}"
            else:
                headers["x-goog-api-key"] = api_key
    else:
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"

    import httpx

    with httpx.Client(timeout=timeout, follow_redirects=True, trust_env=True) as client:
        resp = client.get(url, headers=headers)
        resp.raise_for_status()
        return _parse_models_with_meta(proto, resp.json())


def fetch_upstream_models(
    protocol: str,
    base_url: str,
    api_key: str = "",
    *,
    use_bearer: bool = False,
    timeout: float = 20.0,
) -> list[str]:
    """Fetch available model IDs from an upstream provider for any of the 4 protocols."""
    ids, _ = fetch_upstream_models_with_meta(
        protocol, base_url, api_key, use_bearer=use_bearer, timeout=timeout
    )
    return ids


def fetch_channel_models(channel_id: str, *, select_all: bool = False, path: Path | None = None) -> CustomChannel:
    ch = get_channel(channel_id, path)
    if ch is None:
        raise ValueError(f"unknown channel {channel_id!r}")
    models, meta_map = fetch_upstream_models_with_meta(ch.protocol, ch.base_url, ch.api_key)
    ch.fetched_models = models
    ch.model_metadata = meta_map
    if select_all:
        ch.selected_models = list(models)
    elif ch.selected_models:
        ch.selected_models = [m for m in ch.selected_models if m in models] or ch.selected_models
    return upsert_channel(ch, path)


def select_channel_models(
    channel_id: str,
    models: list[str] | None = None,
    *,
    select_all: bool = False,
    path: Path | None = None,
) -> CustomChannel:
    ch = get_channel(channel_id, path)
    if ch is None:
        raise ValueError(f"unknown channel {channel_id!r}")
    if select_all:
        ch.selected_models = list(ch.fetched_models)
    else:
        ch.selected_models = list(dict.fromkeys(m.strip() for m in (models or []) if m.strip()))
    return upsert_channel(ch, path)


def build_provider_for_protocol(
    protocol: str,
    model: str,
    base_url: str,
    api_key: str | None,
    *,
    use_bearer: bool = False,
    vendor: str = "channel",
    reasoning_effort: str = "",
    extra_headers: dict[str, str] | None = None,
):
    """Instantiate the matching streaming provider for one of the 4 supported protocols."""
    proto = protocol.strip().lower()
    if proto == "openai-responses":
        from .providers.openai_responses import OpenAIResponses

        return OpenAIResponses(
            model,
            api_key=api_key,
            base_url=base_url,
            vendor=vendor,
            reasoning_effort=reasoning_effort,
            extra_headers=extra_headers,
        )
    if proto == "google":
        from .providers.gemini import GeminiProvider

        return GeminiProvider(
            model,
            api_key,
            base_url,
            use_bearer=use_bearer,
            vendor=vendor,
            reasoning_effort=reasoning_effort,
        )
    if proto == "anthropic":
        from .providers.anthropic import AnthropicProvider

        return AnthropicProvider(
            model,
            api_key,
            base_url,
            use_bearer=use_bearer,
            vendor=vendor,
            reasoning_effort=reasoning_effort,
        )
    from .providers.openai_compatible import OpenAICompatibleProvider

    return OpenAICompatibleProvider(
        model,
        api_key,
        base_url,
        vendor=vendor,
        reasoning_effort=reasoning_effort,
    )


def create_channel_provider(rest: str, config) -> Any:
    """Resolve `channel:<channel_id>:<model>` into a live Provider."""
    channel_id, sep, model = rest.partition(":")
    if not sep or not channel_id.strip():
        raise ValueError(f"channel spec needs channel:<id>:<model>, got {rest!r}")
    ch = get_channel(channel_id.strip())
    if ch is None:
        raise ValueError(f"custom channel {channel_id!r} not found in {channels_path()}")
    chosen_model = model.strip() or (ch.selected_models[0] if ch.selected_models else "")
    if not chosen_model:
        raise ValueError(f"custom channel {ch.name!r} has no model selected")
    provider = build_provider_for_protocol(
        ch.normalized_protocol(),
        chosen_model,
        ch.base_url,
        ch.api_key or None,
        vendor=f"channel:{ch.id}",
        reasoning_effort=getattr(config, "reasoning_effort", ""),
    )
    raw_meta = ch.model_metadata.get(chosen_model)
    if raw_meta:
        from .model_meta import ModelMetadata, apply_metadata

        apply_metadata(provider, ModelMetadata.from_dict(raw_meta, model_id=chosen_model))
    return provider
