"""Skydive-style 3-tier human-in-the-loop yield & auto-resume gate.

Instead of hard-killing a task whenever the user nudges the mouse or types a key,
`UserYieldGate` pauses agent input for a short cooldown, hides the virtual pointer,
and signals the brain to capture a fresh frame before resuming. Double-Esc and the
Stop button still hard-stop immediately via `KillSwitch`.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Callable

from ..safety.killswitch import KillSwitch

USER_YIELDED_REOBSERVE = "__user_yielded_reobserve__"


class UserYieldGate:
    """Thread-safe cooldown gate shared by input monitor, executor, and brain."""

    def __init__(
        self,
        *,
        mouse_move_s: float = 1.5,
        mouse_click_s: float = 2.5,
        key_s: float = 2.8,
        on_yield: Callable[[str], None] | None = None,
        on_resume: Callable[[], None] | None = None,
    ) -> None:
        self.mouse_move_s = max(0.05, float(mouse_move_s))
        self.mouse_click_s = max(0.05, float(mouse_click_s))
        self.key_s = max(0.05, float(key_s))
        self._on_yield = on_yield
        self._on_resume = on_resume
        self._lock = threading.Lock()
        self._resume_at: float = 0.0
        self._yielding: bool = False
        self._needs_fresh_frame: bool = False
        self._last_reason: str = ""
        self.interventions: int = 0

    def _cooldown_for(self, kind: str) -> tuple[float, bool]:
        k = str(kind or "").lower()
        if k in ("mouse_down", "mouse_drag", "scroll"):
            return self.mouse_click_s, True
        if k == "key_down":
            return self.key_s, True
        return self.mouse_move_s, False

    def note_user_input(self, kind: str, reason: str = "", *, now: float | None = None) -> float:
        ts = time.monotonic() if now is None else float(now)
        cooldown, force_fresh = self._cooldown_for(kind)
        msg = str(reason or "检测到用户操作，已暂时让位。")
        fire_cb = False
        with self._lock:
            was_yielding = self._yielding and ts < self._resume_at
            prev_reason = self._last_reason
            self._resume_at = max(self._resume_at, ts + cooldown)
            self._yielding = True
            if force_fresh:
                self._needs_fresh_frame = True
            self._last_reason = msg
            self.interventions += 1
            if not was_yielding or msg != prev_reason:
                fire_cb = True
        if fire_cb and self._on_yield is not None:
            try:
                self._on_yield(msg)
            except Exception:
                pass
        return cooldown

    def remaining_s(self, *, now: float | None = None) -> float:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if not self._yielding:
                return 0.0
            rem = self._resume_at - ts
            return rem if rem > 0.0 else 0.0

    def is_yielding(self, *, now: float | None = None) -> bool:
        return self.remaining_s(now=now) > 0.0

    def reset(self) -> None:
        with self._lock:
            self._yielding = False
            self._resume_at = 0.0
            self._needs_fresh_frame = False

    @property
    def needs_fresh_frame(self) -> bool:
        with self._lock:
            return self._needs_fresh_frame

    def consume_fresh_frame(self) -> str | None:
        with self._lock:
            if not self._needs_fresh_frame:
                return None
            self._needs_fresh_frame = False
            return self._last_reason or "user intervened"

    async def wait_clear(self, killswitch: KillSwitch, *, poll_s: float = 0.05) -> bool:
        with self._lock:
            if not self._yielding:
                return False
        step = max(0.01, float(poll_s))
        while True:
            if killswitch.stopped:
                with self._lock:
                    self._yielding = False
                return False
            rem = self.remaining_s()
            if rem <= 0.0:
                break
            await asyncio.sleep(min(step, rem))
        with self._lock:
            self._yielding = False
        if self._on_resume is not None:
            try:
                self._on_resume()
            except Exception:
                pass
        return True
