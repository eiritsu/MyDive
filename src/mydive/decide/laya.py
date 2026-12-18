"""Local Laya System-1 decision model adapter (`laya[:<model>]`).

Supports two local deployment paths:
1. Local HTTP server (`laya-serve`, default http://127.0.0.1:8000/v1) speaking
   the System One `/systemone` JSON protocol (~30ms single-pass inference).
2. In-process Python `laya.Router` when `base_url="local"` and the `laya`
   package is installed in the active Python environment.
"""

from __future__ import annotations

import asyncio
from time import perf_counter

from ..providers._http import client
from .base import Answer, MalformedDecision
from .jev import systemone_answers, systemone_questions
from .structured import levels, validate

DEFAULT_MODEL = "multilingual"
DEFAULT_URL = "http://127.0.0.1:8000/v1"


class LayaDecider:
    text_only = True

    def __init__(self, model: str = DEFAULT_MODEL, *, base_url: str = DEFAULT_URL):
        self.model = model or DEFAULT_MODEL
        self.base_url = (base_url or DEFAULT_URL).strip().rstrip("/")
        self.name = f"laya:{self.model}"
        self._router = None

    def _get_router(self):
        if self._router is None:
            from laya import Router

            self._router = Router(preload=True)
        return self._router

    def _predict_local(self, questions, text: str, start: float) -> list[Answer]:
        router = self._get_router()
        q_map = systemone_questions(questions)
        raw = router.predict(text or "", q_map)
        reply = raw if isinstance(raw, dict) and "answers" in raw else {"answers": raw}
        try:
            return systemone_answers(questions, reply, self.name, start)
        except Exception:
            out: list[Answer] = []
            ms = (perf_counter() - start) * 1000
            table = reply.get("answers") if isinstance(reply, dict) else {}
            for q in questions:
                row = table.get(q.name) if isinstance(table, dict) else None
                a = Answer(q.name, q.kind, backend=self.name, latency_ms=ms)
                if isinstance(row, dict):
                    if q.kind == "predicate":
                        a.probability = float(row.get("noul", row.get("probability", 0.5)))
                    elif q.kind == "choice":
                        probs = row.get("probabilities") or {}
                        a.probabilities = {str(k): float(v) for k, v in probs.items()}
                        a.choice = row.get("choice") or (max(a.probabilities, key=a.probabilities.get) if a.probabilities else None)
                    else:
                        a.score = float(row.get("score", 0.0))
                out.append(a)
            return out

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        start = perf_counter()
        if self.base_url in ("local", "inprocess"):
            return await asyncio.to_thread(self._predict_local, questions, text, start)
        body = {
            "model": self.model,
            "state": {"text": text, "context": state or {}},
            "questions": systemone_questions(questions),
        }
        response = await client(self.base_url).post(f"{self.base_url}/systemone", json=body, timeout=6)
        if response.status_code >= 400:
            raise MalformedDecision(f"Laya server answered HTTP {response.status_code}")
        try:
            return systemone_answers(questions, response.json(), self.name, start)
        except (ValueError, RecursionError):
            raise MalformedDecision("Laya server sent no usable answers") from None


def create(model: str, config) -> LayaDecider:
    return LayaDecider(
        model or DEFAULT_MODEL,
        base_url=config.base_url("laya") or DEFAULT_URL,
    )
