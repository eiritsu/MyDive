"""Local Laya System-1 decision model adapter (`laya[:<model>]`).

Supports two local deployment paths:
1. Local HTTP server (`laya-serve`, default http://127.0.0.1:8000/v1) speaking
   the System One `/systemone` JSON protocol (~30ms single-pass inference).
2. In-process Python `laya.Router` when `base_url="local"` and the `laya`
   package is installed in the active Python environment.
"""

from __future__ import annotations

import asyncio
import threading
from time import perf_counter

from ..providers._http import client
from .base import Answer, MalformedDecision
from .jev import systemone_answers, systemone_questions
from .structured import levels, validate

DEFAULT_MODEL = ""
DEFAULT_URL = "http://127.0.0.1:8000/v1"

_SHARED_ROUTER = None
_SHARED_ROUTER_LOCK = threading.Lock()


class LayaDecider:
    text_only = True

    def __init__(self, model: str = DEFAULT_MODEL, *, base_url: str = DEFAULT_URL, api_key: str | None = None):
        # An empty model means server-side auto-routing; preserve that choice instead of
        # silently pinning every request to the multilingual checkpoint.
        self.model = str(model or "").strip()
        self.api_key = str(api_key or "").strip() or None
        self.base_url = (base_url or DEFAULT_URL).strip().rstrip("/")
        self.name = f"laya:{self.model or 'auto'}"
        self._router = None

    def _get_router(self):
        global _SHARED_ROUTER
        if self._router is not None:
            return self._router
        with _SHARED_ROUTER_LOCK:
            if _SHARED_ROUTER is None:
                try:
                    from laya import Router
                except ImportError:
                    import sys
                    from pathlib import Path

                    venv_dir = Path.home() / ".mydive" / "laya-venv"
                    candidates = (
                        [venv_dir / "Lib" / "site-packages"]
                        if sys.platform == "win32"
                        else list((venv_dir / "lib").glob("python*/site-packages"))
                    )
                    for sp in candidates:
                        if sp.is_dir() and str(sp) not in sys.path:
                            sys.path.append(str(sp))
                    from laya import Router

                # Lazy-load only the requested checkpoint on demand instead of preloading all repos.
                _SHARED_ROUTER = Router(preload=False, default=self.model or "multilingual")
            self._router = _SHARED_ROUTER
        return self._router

    def _predict_local(self, questions, text: str, start: float) -> list[Answer]:
        router = self._get_router()
        q_map = systemone_questions(questions)
        raw = router.predict(text or "", q_map, model=self.model or "multilingual")
        reply = raw if isinstance(raw, dict) and "answers" in raw else {"answers": raw}
        try:
            return systemone_answers(questions, reply, self.name, start)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise MalformedDecision("Laya returned no usable answers") from None

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        start = perf_counter()
        if self.base_url in ("local", "inprocess"):
            return await asyncio.to_thread(self._predict_local, questions, text, start)
        body = {
            "state": {"text": text, "context": state or {}},
            "questions": systemone_questions(questions),
        }
        if self.model:
            body["model"] = self.model
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        response = await client(self.base_url).post(f"{self.base_url}/systemone", json=body, headers=headers, timeout=6)
        if response.status_code >= 400:
            raise MalformedDecision(f"Laya server answered HTTP {response.status_code}")
        try:
            return systemone_answers(questions, response.json(), self.name, start)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise MalformedDecision("Laya server sent no usable answers") from None


def create(model: str, config) -> LayaDecider:
    return LayaDecider(
        model or DEFAULT_MODEL,
        base_url=config.base_url("laya") or DEFAULT_URL,
        api_key=config.api_key("laya"),
    )
