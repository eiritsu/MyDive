"""Event-driven DisplayFrameFence (inspired by SkyDive's DisplayFrameFence.swift).

Replaces noisy background `pump()` frame flooding with a strict fence:
  1) Initial observation (skipping wasted OCR on unrelated host windows before `open "App"`),
  2) Wait for exactly ONE settled frame after each completed action or scan,
  3) Optional slow idle heartbeat only if the screen changed externally while waiting.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from ..capture.ring import FrameRing
    from ..types import Frame


def _norm_app_token(name: str) -> str:
    s = "".join(ch for ch in str(name or "").lower() if ch.isalnum())
    if s.endswith("exe") and len(s) > 3:
        s = s[:-3]
    aliases = {
        "微信": "wechat",
        "weixin": "wechat",
        "飞书": "lark",
        "feishu": "lark",
        "钉钉": "dingtalk",
        "访达": "finder",
        "终端": "terminal",
        "备忘录": "notes",
        "邮件": "mail",
        "msedge": "microsoftedge",
        "edge": "microsoftedge",
        "chrome": "googlechrome",
    }
    return aliases.get(s, s)


def should_skip_initial_ocr(
    task_text: str,
    frontmost_app: str | None,
    matched_apps: list[str] | None,
) -> bool:
    """True when the first frame shows an unrelated host window and the model will first `open` another app.

    Skipping ~1.0-1.5s Vision OCR on an unrelated caller window (like DeepSeek Harness,
    Antigravity, or Terminal) cuts cold-start latency dramatically AND prevents leaking
    unrelated caller text into View 1 of ViewportLedger.
    """
    if not matched_apps or not frontmost_app:
        return False
    front_norm = _norm_app_token(frontmost_app)
    if not front_norm:
        return False
    for app in matched_apps:
        target_norm = _norm_app_token(app)
        if not target_norm:
            continue
        if front_norm == target_norm or front_norm in target_norm or target_norm in front_norm:
            return False
    # Frontmost app does NOT match any app explicitly referenced by the task -> skip initial OCR!
    _ = task_text
    return True


class FrameFence:
    """Strict post-action frame settle fence: wait once, observe one crisp settled frame."""

    def __init__(self, ring: "FrameRing", *, response_timeout_s: float = 0.65, ax_observer=None):
        self.ring = ring
        self.response_timeout_s = max(0.25, float(response_timeout_s))
        self.ax_observer = ax_observer

    async def wait_settled(
        self,
        after_t: float,
        *,
        is_navigation: bool = False,
        check_stop: Callable[[], None] | None = None,
        timeout_s: float | None = None,
        capturer=None,
        ax_observer=None,
    ) -> tuple["Frame | None", bool]:
        """Wait for the screen to respond AFTER an action finishes executing and settle cleanly.

        Returns `(settled_frame, changed_after_post)`.
        """
        obs = ax_observer if ax_observer is not None else self.ax_observer
        post_mono = time.monotonic()
        if capturer is not None and hasattr(capturer, "trigger_now"):
            with suppress(Exception):
                capturer.trigger_now()
        wait_s = self.response_timeout_s if timeout_s is None else max(0.20, float(timeout_s))
        changed = await self.ring.wait_change_after(after_t, wait_s)
        if check_stop is not None:
            check_stop()
        if obs is not None and obs.changed_since(post_mono):
            # Debounce rapid AX notifications (~90ms quiet window) and wake capture once settled.
            deadline = time.monotonic() + (0.28 if is_navigation else 0.16)
            while obs.quiet_for() < 0.09 and time.monotonic() < deadline:
                if check_stop is not None:
                    check_stop()
                await asyncio.sleep(0.03)
            if capturer is not None and hasattr(capturer, "trigger_now"):
                with suppress(Exception):
                    capturer.trigger_now()
            ax_frame = await self.ring.wait_change_after(
                (changed.t if changed is not None else after_t), 0.15
            )
            if ax_frame is not None:
                changed = ax_frame
        if changed is not None and is_navigation:
            # Give window switch / search selection up to 2 short settle windows (~180ms each)
            for _ in range(2):
                nxt = await self.ring.wait_change_after(changed.t, 0.18)
                if nxt is None:
                    break
                changed = nxt
                if check_stop is not None:
                    check_stop()
        elif changed is not None:
            with suppress(Exception):
                nxt = await self.ring.wait_change_after(changed.t, 0.13)
                if nxt is not None:
                    changed = nxt
                    if check_stop is not None:
                        check_stop()
        elif capturer is not None and hasattr(capturer, "trigger_now"):
            # Force one fresh post-action capture so we never return a stale pre-click frame
            with suppress(Exception):
                capturer.trigger_now()
            fresh = await self.ring.wait_for(lambda f: f.t > after_t, timeout=0.22)
            if fresh is not None:
                return fresh, bool(fresh.changed)
        return (changed or self.ring.newest()), (changed is not None)
