"""Universal continuous scroll-and-collect primitive (`scan_scroll`).

Bridges the physical latency gap between public LLM APIs and native WebRTC video models:
instead of burning 10 × 5s cloud round-trips to read a scrollable chat, email thread,
feed, list, or document, the agent invokes ONE `scan_scroll(...)` call. MyDive executes
smooth half-viewport scrolls locally (~0.35-0.45s/screen), runs fast on-device OCR on
each settled screen, automatically filters pinned static chrome (sidebars/headers/toolbars),
stops the instant any `stop_when` boundary marker or scroll edge is reached, and returns
the complete stitched verbatim text directly to the model.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..desktop_engine import CheckedActions
    from ..local_vision import ViewportLedger
    from ..types import Frame


@dataclass
class ScanScrollResult:
    ok: bool
    steps_executed: int
    stopped_reason: str  # matched_stop_when | boundary_reached | max_steps_reached | interrupted | error
    matched_marker: str = ""
    captured_screens: int = 0
    stitched_text: str = ""
    final_frame: "Frame | None" = None
    final_ocr_lines: list[str] | None = None
    error: str = ""

    def to_payload(self, *, max_text_chars: int = 6000) -> dict:
        out: dict = {
            "ok": self.ok,
            "steps_executed": self.steps_executed,
            "stopped_reason": self.stopped_reason,
            "captured_screens": self.captured_screens,
        }
        if self.matched_marker:
            out["matched_marker"] = self.matched_marker
        if self.error:
            out["error"] = self.error
        if self.stitched_text:
            text = self.stitched_text
            if len(text) > max_text_chars:
                text = text[:max_text_chars] + "\n...[truncated]"
            out["stitched_text"] = text
        return out


def _pick_scroll_point_norm1000(
    frame: "Frame",
    x: int | None,
    y: int | None,
) -> tuple[int, int]:
    """Choose a safe 0-1000 scroll point inside the active window's main content pane."""
    from ..local_vision import frontmost_window_info

    win_info = frontmost_window_info(frame)
    if win_info is not None:
        wx1, wy1, wx2, wy2 = win_info["bounds_norm1000"]
        ww = max(1, wx2 - wx1)
        wh = max(1, wy2 - wy1)
        if x is not None and y is not None:
            sx = max(wx1 + 12, min(wx2 - 12, int(x)))
            sy = max(wy1 + 16, min(wy2 - 16, int(y)))
            return sx, sy
        # Default safe empty-margin anchor: right-of-center (~72% X, ~46% Y) avoids left nav
        # sidebars, top headers, and bottom compose/input boxes across most desktop apps.
        return wx1 + int(ww * 0.72), wy1 + int(wh * 0.46)
    if x is not None and y is not None:
        return max(10, min(990, int(x))), max(10, min(990, int(y)))
    return 650, 480


def _match_stop_markers(
    ocr_lines: list[str],
    markers: list[str],
    *,
    exclude_keys: set[str] | None = None,
) -> str:
    """Check if any marker appears in non-static OCR lines (ignoring decorative emoji/symbols)."""
    from ..local_vision import _strip_decor, normalized, parse_ocr_lines

    if not markers or not ocr_lines:
        return ""
    clean_markers = [(m, normalized(m), _strip_decor(m)) for m in markers if str(m or "").strip()]
    if not clean_markers:
        return ""
    excl = exclude_keys or set()
    for raw_line in ocr_lines:
        toks = parse_ocr_lines([raw_line])
        joined = " | ".join(t[2] for t in toks) if toks else raw_line
        key = normalized(joined)
        if key in excl:
            continue
        clean_joined = _strip_decor(joined)
        for orig, nm, cm in clean_markers:
            if (nm and nm in key) or (cm and len(cm) >= 2 and cm in clean_joined):
                return orig
    return ""


async def run_scan_scroll(
    actions: "CheckedActions",
    initial_frame: "Frame",
    *,
    direction: str = "up",
    x: int | None = None,
    y: int | None = None,
    max_steps: int = 8,
    stop_when: list[str] | None = None,
    ledger: "ViewportLedger | None" = None,
    initial_ocr_lines: list[str] | None = None,
    step_dy: int = 7,
) -> ScanScrollResult:
    """Execute smooth continuous half-screen scrolling with local OCR stitching & boundary stop."""
    from ..local_vision import (
        ViewportLedger,
        diff_ocr_content,
        frontmost_window_info,
        ocr_region_norm1000,
    )

    brain = actions.brain
    dir_low = str(direction or "up").strip().lower()
    if dir_low not in ("up", "down"):
        dir_low = "up"
    dy_mag = max(4, min(9, abs(int(step_dy or 7))))
    signed_dy = -dy_mag if dir_low == "up" else dy_mag
    steps_cap = max(1, min(14, int(max_steps or 8)))
    markers = [str(m).strip() for m in (stop_when or []) if str(m or "").strip()]

    active_ledger = ledger if ledger is not None else ViewportLedger()
    cur_frame = brain.ring.newest() or initial_frame
    win_info = frontmost_window_info(cur_frame)
    front_app = (win_info or {}).get("owner") or brain.frontmost_app() or ""
    sx, sy = _pick_scroll_point_norm1000(cur_frame, x, y)

    # Capture & record baseline screen before scrolling (if not already present)
    prev_ocr = list(initial_ocr_lines) if initial_ocr_lines else []
    if not prev_ocr:
        with suppress(Exception):
            async with asyncio.timeout(2.2):
                prev_ocr, _, _ = await asyncio.to_thread(
                    ocr_region_norm1000, cur_frame, None, frontmost_only=True, limit=135
                )
    if prev_ocr:
        active_ledger.record(
            cur_frame,
            prev_ocr,
            frontmost_app=str(front_app),
            win_bounds=win_info["bounds_norm1000"] if win_info is not None else None,
            scroll_dy=0,
            new_section=(active_ledger.section_count == 0),
        )

    # Check if stop_when is ALREADY visible on the starting screen before scrolling!
    if markers and prev_ocr:
        # Exclude static keys if known
        static_keys = active_ledger._sections[-1]["static_keys"] if active_ledger._sections else set()
        hit0 = _match_stop_markers(prev_ocr, markers, exclude_keys=static_keys)
        if hit0:
            return ScanScrollResult(
                ok=True,
                steps_executed=0,
                stopped_reason="matched_stop_when",
                matched_marker=hit0,
                captured_screens=active_ledger.screen_count,
                stitched_text=active_ledger.render_ledger(max_chars=6500),
                final_frame=cur_frame,
                final_ocr_lines=prev_ocr,
            )

    steps_done = 0
    stalled = 0
    stopped_reason = "max_steps_reached"
    matched_marker = ""
    brain.print(f"连续平滑采集：向{'上' if dir_low == 'up' else '下'}最多 {steps_cap} 屏（起点 {sx},{sy}）")

    for _ in range(steps_cap):
        if brain._stopping():
            stopped_reason = "interrupted"
            break
        try:
            await actions.post([f"scroll {sx} {sy} 0 {signed_dy}"], cur_frame, space="norm1000")
        except Exception as exc:
            return ScanScrollResult(
                ok=(steps_done > 0),
                steps_executed=steps_done,
                stopped_reason="error",
                captured_screens=active_ledger.screen_count,
                stitched_text=active_ledger.render_ledger(max_chars=6500),
                final_frame=cur_frame,
                final_ocr_lines=prev_ocr,
                error=str(exc)[:180],
            )
        steps_done += 1
        # Wait for a frame AFTER smooth scrolling finished (never a pre-scroll hover frame!)
        post_done_t = brain.clock.now()
        capturer = getattr(brain, "capturer", None)
        if capturer is not None and hasattr(capturer, "trigger_now"):
            with suppress(Exception):
                capturer.trigger_now()
        changed = await brain.ring.wait_change_after(max(0.0, post_done_t - 0.05), 0.45)
        if changed is not None:
            with suppress(Exception):
                nxt = await brain.ring.wait_change_after(changed.t, 0.12)
                if nxt is not None:
                    changed = nxt
        elif capturer is not None and hasattr(capturer, "trigger_now"):
            with suppress(Exception):
                capturer.trigger_now()
            fresh = await brain.ring.wait_for(lambda f: f.t > post_done_t, timeout=0.20)
            if fresh is not None:
                cur_frame = fresh
        if brain._stopping():
            stopped_reason = "interrupted"
            break

        cur_frame = changed or brain.ring.newest() or cur_frame
        win_info = frontmost_window_info(cur_frame)
        front_app = (win_info or {}).get("owner") or front_app

        cur_ocr: list[str] = []
        with suppress(Exception):
            async with asyncio.timeout(2.0):
                cur_ocr, _, _ = await asyncio.to_thread(
                    ocr_region_norm1000, cur_frame, None, frontmost_only=True, limit=135
                )

        if cur_ocr:
            active_ledger.record(
                cur_frame,
                cur_ocr,
                frontmost_app=str(front_app),
                win_bounds=win_info["bounds_norm1000"] if win_info is not None else None,
                scroll_dy=signed_dy,
                new_section=False,
            )

        odiff = diff_ocr_content(prev_ocr, cur_ocr) if (prev_ocr and cur_ocr) else {"changed": changed is not None, "added": []}
        if not odiff["changed"]:
            stalled += 1
            if stalled >= 2 or (changed is None and stalled >= 1):
                stopped_reason = "boundary_reached"
                prev_ocr = cur_ocr or prev_ocr
                break
        else:
            stalled = 0

        if markers and cur_ocr:
            # Prefer checking newly appeared lines first so pinned static sidebar text can NEVER false-trigger!
            static_keys = active_ledger._sections[-1]["static_keys"] if active_ledger._sections else set()
            added_lines = [str(x) for x in (odiff.get("added") or [])]
            hit = _match_stop_markers(added_lines, markers) if added_lines else ""
            if not hit and static_keys:
                hit = _match_stop_markers(cur_ocr, markers, exclude_keys=static_keys)
            if hit:
                matched_marker = hit
                stopped_reason = "matched_stop_when"
                prev_ocr = cur_ocr
                break

        prev_ocr = cur_ocr or prev_ocr

    brain._log(
        "scan_scroll_done",
        direction=dir_low,
        steps=steps_done,
        reason=stopped_reason,
        marker=matched_marker,
        screens=active_ledger.screen_count,
    )
    return ScanScrollResult(
        ok=True,
        steps_executed=steps_done,
        stopped_reason=stopped_reason,
        matched_marker=matched_marker,
        captured_screens=active_ledger.screen_count,
        stitched_text=active_ledger.render_ledger(max_chars=6500),
        final_frame=cur_frame,
        final_ocr_lines=prev_ocr,
    )
