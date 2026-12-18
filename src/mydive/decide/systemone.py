"""DeskDive-compatible SystemOne visual verifier (VLX-Decide-1.0-2B) & grounding helper."""

from __future__ import annotations

import base64
import re
from time import perf_counter
from typing import Any

import httpx

from ..providers._http import client
from .base import Answer, MalformedDecision
from .jev import systemone_answers, systemone_questions
from .structured import validate

DEFAULT_URL = "http://127.0.0.1:8000"
DEFAULT_MODEL = "omlab/VLX-Decide-1.0-2B"


def _normalize_systemone_url(base_url: str) -> str:
    url = (base_url or DEFAULT_URL).strip().rstrip("/")
    if url.endswith("/v1/systemone"):
        return url
    if url.endswith("/v1"):
        return f"{url}/systemone"
    return f"{url}/v1/systemone"


def _frame_data_url(img: Any) -> str | None:
    if hasattr(img, "data_url"):
        return img.data_url()
    if isinstance(img, (bytes, bytearray)) and img:
        return "data:image/jpeg;base64," + base64.b64encode(bytes(img)).decode("ascii")
    if isinstance(img, str) and img.startswith("data:image/"):
        return img
    return None


class SystemOneDecider:
    """Visual/text System-1 verifier speaking the `/v1/systemone` JSON contract."""

    text_only = False

    def __init__(self, model: str = DEFAULT_MODEL, *, base_url: str = DEFAULT_URL, api_key: str = ""):
        self.model = (model or DEFAULT_MODEL).strip()
        self.base_url = (base_url or DEFAULT_URL).strip().rstrip("/")
        self.endpoint = _normalize_systemone_url(self.base_url)
        self.api_key = (api_key or "").strip()
        self.name = f"systemone:{self.model}"

    async def decide(self, questions, *, text="", images=(), state=None) -> list[Answer]:
        if not questions:
            return []
        validate(questions)
        start = perf_counter()
        body: dict[str, Any] = {
            "model": self.model,
            "state": {"goal": text, "text": text, **(state if isinstance(state, dict) else {})},
            "questions": systemone_questions(questions),
        }
        urls = [u for u in (_frame_data_url(im) for im in (images or ())) if u]
        if len(urls) >= 2:
            body["before"] = urls[-2]
            body["after"] = urls[-1]
        elif len(urls) == 1:
            body["after"] = urls[0]
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        resp = await client(self.base_url).post(self.endpoint, json=body, headers=headers, timeout=8)
        if resp.status_code >= 400:
            raise MalformedDecision(f"SystemOne 服务返回 HTTP {resp.status_code}")
        try:
            data = resp.json()
            if isinstance(data, dict) and "answers" not in data:
                # Some VLX deployments return flat {question_name: prob_or_dict}
                data = {"answers": data}
            return systemone_answers(questions, data, self.name, start)
        except (ValueError, RecursionError):
            raise MalformedDecision("SystemOne 服务未返回有效结果") from None


def probe_endpoint(base_url: str, api_key: str = "") -> dict[str, Any]:
    """Quickly test a SystemOne / Laya / Grounding HTTP endpoint via /healthz or /v1/models."""
    url = (base_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("请先填写服务地址。")
    root = re.sub(r"/v1(?:/systemone)?$", "", url)
    headers = {"Authorization": f"Bearer {api_key.strip()}"} if api_key.strip() else {}
    t0 = perf_counter()
    last_err = ""
    for candidate in (f"{root}/healthz", f"{root}/v1/models", f"{url}/models", url):
        try:
            r = httpx.get(candidate, headers=headers, timeout=4.0)
            if r.status_code < 400:
                return {"ok": True, "url": candidate, "status": r.status_code, "elapsed_ms": round((perf_counter() - t0) * 1000)}
            last_err = f"HTTP {r.status_code} ({candidate})"
        except Exception as exc:
            last_err = str(exc)
    raise RuntimeError(last_err or "无法连接到指定端点。")


async def ground_target(
    description: str,
    image_jpeg: bytes,
    *,
    base_url: str,
    model: str,
    api_key: str = "",
    width: int = 1280,
    height: int = 720,
) -> tuple[int, int] | None:
    """Optional OpenAI-compat visual grounder (e.g., Qwen3.5-4B / UI-TARS) returning (x, y) in screenshot pixels."""
    if not base_url or not model or not image_jpeg:
        return None
    root = base_url.strip().rstrip("/")
    endpoint = root if root.endswith("/chat/completions") else f"{root}/chat/completions"
    b64 = base64.b64encode(image_jpeg).decode("ascii")
    headers = {"Authorization": f"Bearer {api_key.strip()}"} if api_key.strip() else None
    payload = {
        "model": model.strip(),
        "temperature": 0,
        "max_tokens": 32,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"Return ONLY the pixel center `x y` (within {width}x{height}) of UI element: {description}",
                    },
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ],
    }
    resp = await client(root).post(endpoint, json=payload, headers=headers, timeout=6)
    if resp.status_code >= 400:
        return None
    content = str((((resp.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
    nums = [int(n) for n in re.findall(r"\d+", content)]
    if len(nums) >= 2:
        x, y = nums[0], nums[1]
        if 0 <= x <= width and 0 <= y <= height:
            return x, y
    return None
