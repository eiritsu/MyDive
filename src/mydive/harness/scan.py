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
import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import date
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
    direction: str = "up"

    def to_payload(self, *, max_text_chars: int = 6000) -> dict:
        out: dict = {
            "ok": self.ok,
            "direction": self.direction,
            "steps_executed": self.steps_executed,
            "stopped_reason": self.stopped_reason,
            "captured_screens": self.captured_screens,
        }
        if self.stopped_reason == "boundary_reached":
            out["edge_note"] = (
                "Reached bottom scroll boundary (cannot scroll further down)."
                if self.direction == "down"
                else "Reached top scroll boundary (cannot scroll further up)."
            )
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


def _detect_pane_bounds_from_motion(
    prev_ocr: list[str],
    cur_ocr: list[str],
    sx: int,
    sy: int,
    win_info: dict | None,
    *,
    ocr_space: str = "norm1000",
) -> tuple[float, float, float, float] | None:
    """Detect the active scrolled pane's relative (left_rx, right_rx, top_ry, bottom_ry)
    from token motion across a single scroll step. Works generically for 1/2/3/4-column layouts."""
    from ..local_vision import _strip_decor, normalized, parse_ocr_lines

    if not prev_ocr or not cur_ocr or not win_info or not win_info.get("bounds_norm1000"):
        return None
    nx1, ny1, nx2, ny2 = win_info["bounds_norm1000"]
    nww = max(1, nx2 - nx1)
    rel_sx = max(0.0, min(1.0, (sx - nx1) / nww))
    if ocr_space == "px" and win_info.get("bounds_px"):
        wx1, wy1, wx2, wy2 = win_info["bounds_px"]
    else:
        wx1, wy1, wx2, wy2 = nx1, ny1, nx2, ny2
    ww = max(1, wx2 - wx1)
    wh = max(1, wy2 - wy1)

    def _collect(lines: list[str]) -> list[tuple[float, float, str, str]]:
        out: list[tuple[float, float, str, str]] = []
        for raw_line in lines:
            for tx, ty, text in parse_ocr_lines([raw_line]):
                rx = (tx - wx1) / ww
                ry = (ty - wy1) / wh
                if 0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0:
                    out.append((rx, ry, normalized(text), _strip_decor(text)))
        return out

    prev_toks = _collect(prev_ocr)
    cur_toks = _collect(cur_ocr)
    if not prev_toks or not cur_toks:
        return None

    def _is_pinned(rx1: float, ry1: float, k1: str, c1: str) -> bool:
        for rx2, ry2, k2, c2 in cur_toks:
            drx = abs(rx2 - rx1)
            dry = abs(ry2 - ry1)
            if drx <= 0.018 and dry <= 0.015:
                if k2 == k1 or (c1 and c2 and (c1 in c2 or c2 in c1)):
                    return True
                if drx <= 0.010 and dry <= 0.008 and c1 and c2:
                    shorter = min(len(c1), len(c2))
                    longer = max(len(c1), len(c2))
                    if shorter >= 2 and longer <= shorter + 2:
                        overlap = sum(min(c1.count(ch), c2.count(ch)) for ch in set(c1))
                        if overlap / longer >= 0.60:
                            return True
        return False

    pinned_flags = [_is_pinned(rx, ry, k, c) for rx, ry, k, c in prev_toks]

    # Verify genuine scroll motion near the scroll anchor before locating static walls.
    unpinned_near = sum(
        1
        for (rx, ry, _, _), pin in zip(prev_toks, pinned_flags)
        if not pin and 0.14 <= ry <= 0.90 and abs(rx - rel_sx) <= 0.25
    )
    if unpinned_near < 2:
        return None

    # Partition body tokens into 20 horizontal bins and detect left/right pinned column walls.
    bins: list[list[tuple[float, float, bool]]] = [[] for _ in range(20)]
    for (rx, ry, _, _), pin in zip(prev_toks, pinned_flags):
        if 0.14 <= ry <= 0.90:
            b = min(19, max(0, int(rx * 20)))
            bins[b].append((rx, ry, pin))

    sb = min(19, max(0, int(rel_sx * 20)))

    def _is_wall_bin(b_idx: int) -> list[tuple[float, float, bool]] | None:
        items = bins[b_idx]
        if len(items) < 2:
            return None
        pinned_items = [it for it in items if it[2]]
        if len(pinned_items) / len(items) < 0.70:
            return None
        rys = [it[1] for it in pinned_items]
        if (max(rys) - min(rys)) < 0.05:
            return None
        return pinned_items

    left_rx = 0.0
    for b in range(sb - 2, -1, -1):
        wall = _is_wall_bin(b)
        if wall is not None:
            left_rx = min(rel_sx - 0.04, max(it[0] for it in wall) + 0.018)
            break

    right_rx = 1.0
    for b in range(sb + 2, 20):
        wall = _is_wall_bin(b)
        if wall is not None:
            right_rx = max(rel_sx + 0.04, min(it[0] for it in wall) - 0.018)
            break

    top_ry = 0.11
    bottom_ry = 0.94
    for (rx, ry, _, _), pin in zip(prev_toks, pinned_flags):
        if pin and left_rx <= rx <= right_rx:
            if 0.0 <= ry <= 0.19:
                top_ry = min(0.22, max(top_ry, ry + 0.016))
            elif 0.80 <= ry <= 1.0:
                bottom_ry = max(0.75, min(bottom_ry, ry - 0.014))

    if (right_rx - left_rx) < 0.18 or (bottom_ry - top_ry) < 0.35:
        return None
    return (left_rx, right_rx, top_ry, bottom_ry)


def _extract_pane_header(
    ocr_lines: list[str],
    pane_bounds: tuple[float, float, float, float] | None,
    win_info: dict | None,
    *,
    sx: int = 650,
    ocr_space: str = "norm1000",
) -> str:
    """Extract the top-most title row belonging to the active scrolled pane."""
    from ..local_vision import parse_ocr_lines

    if not ocr_lines or not win_info or not win_info.get("bounds_norm1000"):
        return ""
    nx1, ny1, nx2, ny2 = win_info["bounds_norm1000"]
    nww = max(1, nx2 - nx1)
    rel_sx = (sx - nx1) / nww
    if ocr_space == "px" and win_info.get("bounds_px"):
        wx1, wy1, wx2, wy2 = win_info["bounds_px"]
    else:
        wx1, wy1, wx2, wy2 = nx1, ny1, nx2, ny2
    ww = max(1, wx2 - wx1)
    wh = max(1, wy2 - wy1)
    if pane_bounds is not None:
        left_rx, right_rx, _, _ = pane_bounds
    elif rel_sx >= 0.42:
        left_rx, right_rx = 0.36, 1.0
    else:
        left_rx, right_rx = 0.0, 1.0

    candidates: list[tuple[float, float, str]] = []
    for raw_line in ocr_lines:
        for tx, ty, text in parse_ocr_lines([raw_line]):
            rx = (tx - wx1) / ww
            ry = (ty - wy1) / wh
            if left_rx <= rx <= right_rx and 0.0 <= ry <= 0.095 and str(text).strip():
                candidates.append((ry, rx, str(text).strip()))
    if not candidates:
        return ""
    candidates.sort(key=lambda it: (it[0], it[1]))
    top_ry = candidates[0][0]
    row = [it for it in candidates if (it[0] - top_ry) <= 0.028]
    row.sort(key=lambda it: it[1])
    return " | ".join(it[2] for it in row)[:80]


def _filter_ocr_for_scroll_pane(
    ocr_lines: list[str],
    sx: int,
    sy: int,
    win_info: dict | None,
    *,
    ocr_space: str = "norm1000",
    pane_bounds: tuple[float, float, float, float] | None = None,
) -> list[str]:
    """Keep only OCR tokens belonging to the scrolled pane (and away from top/bottom chrome).

    Prevents a pinned left sidebar/chat-list (e.g. showing '昨天' or '12月27日') from
    false-triggering `stop_when` or leaking into Active Pane Evidence.
    """
    from ..local_vision import parse_ocr_lines

    if not ocr_lines or not win_info or not win_info.get("bounds_norm1000"):
        return ocr_lines
    nx1, ny1, nx2, ny2 = win_info["bounds_norm1000"]
    nww = max(1, nx2 - nx1)
    rel_sx = (sx - nx1) / nww
    if ocr_space == "px" and win_info.get("bounds_px"):
        wx1, wy1, wx2, wy2 = win_info["bounds_px"]
    else:
        wx1, wy1, wx2, wy2 = nx1, ny1, nx2, ny2
    ww = max(1, wx2 - wx1)
    wh = max(1, wy2 - wy1)
    filtered: list[str] = []
    parsed_any = False
    for raw_line in ocr_lines:
        toks = parse_ocr_lines([raw_line])
        if not toks:
            continue
        parsed_any = True
        kept: list[str] = []
        for tx, ty, text in toks:
            rx = (tx - wx1) / ww
            ry = (ty - wy1) / wh
            if pane_bounds is not None:
                left_rx, right_rx, top_ry, bottom_ry = pane_bounds
                if not (left_rx <= rx <= right_rx and top_ry <= ry <= bottom_ry):
                    continue
            else:
                if ry < 0.11 or ry > 0.94:
                    continue
                if rel_sx >= 0.42 and rx < 0.36:
                    continue
                if rel_sx <= 0.38 and rx > 0.44:
                    continue
            kept.append(f"@{tx},{ty} {text}")
        if kept:
            filtered.append(" | ".join(kept))
    return filtered if parsed_any else ocr_lines


_WEEKDAY_CHARS = ("一", "二", "三", "四", "五", "六", "日")
_DATE_BOUNDARY_HINT_RE = re.compile(r"昨天|前天|yesterday|星期|周[一二三四五六日天]|月|202\d", re.I)
_REL_EARLIER_RE = re.compile(r"^(?:昨天|前天|yesterday)(?:\s+\d{1,2}:\d{2})?$", re.I)
_WEEKDAY_DIVIDER_RE = re.compile(r"^(?:星期|周)([一二三四五六日天])(?:\s+\d{1,2}:\d{2})?$")
_CN_DATE_DIVIDER_RE = re.compile(
    r"^(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日?(?:\s+\d{1,2}:\d{2})?$"
)
_ISO_DATE_DIVIDER_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:\s+\d{1,2}:\d{2})?$")


def _is_date_boundary_markers(markers: list[str]) -> bool:
    return any(_DATE_BOUNDARY_HINT_RE.search(str(m or "")) for m in markers)


def _match_earlier_date_divider(
    ocr_lines: list[str],
    *,
    exclude_keys: set[str] | None = None,
    today: date | None = None,
) -> str:
    """Match a standalone calendar-date divider strictly earlier than `today`."""
    from ..local_vision import normalized, parse_ocr_lines

    if not ocr_lines:
        return ""
    ref_today = today or date.today()
    excl = exclude_keys or set()
    for raw_line in ocr_lines:
        toks = parse_ocr_lines([raw_line])
        joined = " | ".join(t[2] for t in toks) if toks else raw_line
        if normalized(joined) in excl:
            continue
        candidates: list[str] = []
        if toks:
            for _, _, txt in toks:
                t = " ".join(str(txt or "").split()).strip()
                if t and len(t) <= 24:
                    candidates.append(t)
        compact_joined = " ".join(joined.replace(" | ", " ").split()).strip()
        if compact_joined and len(compact_joined) <= 24:
            candidates.append(compact_joined)
        for cand in candidates:
            if normalized(cand) in excl:
                continue
            if _REL_EARLIER_RE.fullmatch(cand):
                return cand
            mw = _WEEKDAY_DIVIDER_RE.fullmatch(cand)
            if mw:
                wch = "日" if mw.group(1) == "天" else mw.group(1)
                if wch != _WEEKDAY_CHARS[ref_today.weekday()]:
                    return cand
                continue
            mc = _CN_DATE_DIVIDER_RE.fullmatch(cand)
            if mc:
                yr_s, mo_s, dy_s = mc.group(1), mc.group(2), mc.group(3)
                mo, dy = int(mo_s), int(dy_s)
                if not (1 <= mo <= 12 and 1 <= dy <= 31):
                    continue
                yr = int(yr_s) if yr_s else ref_today.year
                try:
                    parsed = date(yr, mo, dy)
                except ValueError:
                    continue
                if not yr_s:
                    if parsed > ref_today and mo > ref_today.month:
                        try:
                            parsed = date(ref_today.year - 1, mo, dy)
                        except ValueError:
                            continue
                    elif (ref_today - parsed).days > 300:
                        try:
                            parsed = date(ref_today.year + 1, mo, dy)
                        except ValueError:
                            continue
                if parsed < ref_today:
                    return cand
                continue
            mi = _ISO_DATE_DIVIDER_RE.fullmatch(cand)
            if mi:
                yr, mo, dy = int(mi.group(1)), int(mi.group(2)), int(mi.group(3))
                try:
                    parsed = date(yr, mo, dy)
                except ValueError:
                    continue
                if parsed < ref_today:
                    return cand
    return ""


def _match_stop_markers(
    ocr_lines: list[str],
    markers: list[str],
    *,
    exclude_keys: set[str] | None = None,
    today: date | None = None,
    allow_earlier_date: bool = True,
) -> str:
    """Check if any marker (literal/regex) or earlier date divider appears in non-static OCR lines."""
    from ..local_vision import _strip_decor, normalized, parse_ocr_lines

    if not markers or not ocr_lines:
        return ""
    clean_markers = [(m, normalized(m), _strip_decor(m)) for m in markers if str(m or "").strip()]
    if not clean_markers:
        return ""
    excl = exclude_keys or set()
    regex_meta = ("|", "\\", "[", "(", "^", "$")
    for raw_line in ocr_lines:
        toks = parse_ocr_lines([raw_line])
        joined = " | ".join(t[2] for t in toks) if toks else raw_line
        key = normalized(joined)
        if key in excl:
            continue
        clean_joined = _strip_decor(joined)
        for orig, nm, cm in clean_markers:
            if any(ch in orig for ch in regex_meta):
                try:
                    if re.search(orig, joined, re.I) or re.search(orig, clean_joined, re.I):
                        return orig
                except re.error:
                    pass
            if (nm and nm in key) or (cm and len(cm) >= 2 and cm in clean_joined):
                return orig
    if allow_earlier_date and _is_date_boundary_markers(markers):
        return _match_earlier_date_divider(ocr_lines, exclude_keys=excl, today=today)
    return ""


async def run_scan_scroll(
    actions: "CheckedActions",
    initial_frame: "Frame",
    *,
    direction: str = "up",
    x: int | None = None,
    y: int | None = None,
    max_steps: int = 0,
    stop_when: list[str] | None = None,
    ledger: "ViewportLedger | None" = None,
    pane_ledger: "ViewportLedger | None" = None,
    initial_ocr_lines: list[str] | None = None,
    initial_ocr_space: str = "norm1000",
    step_dy: int = 7,
) -> ScanScrollResult:
    """Execute smooth continuous half-screen scrolling with local OCR stitching & boundary stop."""
    from ..desktop_engine import UserYieldedError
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
    # Do not artificially truncate scrolling (e.g. at 14 screens); scroll until stop_when,
    # real scroll boundary, or user interruption, with only a generous runaway safety fuse.
    steps_cap = max(1, min(200, int(max_steps))) if (max_steps and int(max_steps) > 0) else 200
    markers = [str(m).strip() for m in (stop_when or []) if str(m or "").strip()]

    active_ledger = ledger if ledger is not None else ViewportLedger()
    # Reuse the caller's per-view pane_ledger when continuing within the SAME view so
    # multiple scan_scroll calls merge cleanly without leaking old chats or discarding earlier screens.
    scan_ledger = pane_ledger if pane_ledger is not None else ViewportLedger()
    cur_frame = brain.ring.newest() or initial_frame
    win_info = frontmost_window_info(cur_frame)
    front_app = (win_info or {}).get("owner") or brain.frontmost_app() or ""
    sx, sy = _pick_scroll_point_norm1000(cur_frame, x, y)

    # Capture & record baseline screen before scrolling (if not already present in norm1000 space).
    # Delay committing baseline into `scan_ledger` until after Scroll #1 so motion-based
    # multi-column wall detection can filter out pinned sidebars/chat-lists/sub-tabs cleanly!
    baseline_frame = cur_frame
    baseline_win_info = win_info
    baseline_app = str(front_app)
    pane_bounds: tuple[float, float, float, float] | None = None
    baseline_committed = False

    prev_ocr = list(initial_ocr_lines) if (initial_ocr_lines and initial_ocr_space == "norm1000") else []
    if not prev_ocr:
        with suppress(Exception):
            async with asyncio.timeout(2.2):
                prev_ocr, _, _ = await asyncio.to_thread(
                    ocr_region_norm1000, cur_frame, None, frontmost_only=True, limit=135
                )
    baseline_ocr = list(prev_ocr)
    pane_prev = _filter_ocr_for_scroll_pane(prev_ocr, sx, sy, win_info) if prev_ocr else []
    if prev_ocr:
        active_ledger.record(
            cur_frame,
            prev_ocr,
            frontmost_app=str(front_app),
            win_bounds=win_info["bounds_norm1000"] if win_info is not None else None,
            scroll_dy=0,
            new_section=(active_ledger.section_count == 0),
        )

    allow_earlier_date = dir_low == "up"
    # Check if stop_when is ALREADY visible in the scrolled pane before scrolling!
    # Only run pre-scroll marker abort when scrolling UP; when scrolling DOWN (probing toward
    # the newest bottom), always attempt to scroll first so an older date already on screen
    # never false-aborts at steps=0!
    # Restrict pre-scroll check to a tight band around `sx` so a 3-column middle sidebar
    # (e.g. another chat showing '昨天' at rx~0.48) never false-triggers before Scroll #1.
    if dir_low == "up" and markers and baseline_ocr:
        pre_band: tuple[float, float, float, float] | None = None
        if win_info is not None and win_info.get("bounds_norm1000"):
            nx1, _, nx2, _ = win_info["bounds_norm1000"]
            rel_sx0 = max(0.0, min(1.0, (sx - nx1) / max(1, nx2 - nx1)))
            pre_band = (max(0.0, rel_sx0 - 0.22), min(1.0, rel_sx0 + 0.22), 0.13, 0.92)
        pre_check_lines = _filter_ocr_for_scroll_pane(baseline_ocr, sx, sy, win_info, pane_bounds=pre_band)
        static_keys = scan_ledger._sections[-1]["static_keys"] if scan_ledger._sections else set()
        hit0 = _match_stop_markers(
            pre_check_lines,
            markers,
            exclude_keys=static_keys,
            allow_earlier_date=allow_earlier_date,
        )
        if hit0:
            hdr0 = _extract_pane_header(baseline_ocr, pane_bounds, baseline_win_info, sx=sx)
            scan_ledger.record(
                baseline_frame,
                pre_check_lines,
                frontmost_app=baseline_app,
                win_bounds=baseline_win_info["bounds_norm1000"] if baseline_win_info is not None else None,
                scroll_dy=0,
                section_label=hdr0,
                new_section=(scan_ledger.section_count == 0),
            )
            brain._log(
                "scan_scroll_done",
                direction=dir_low,
                steps=0,
                reason="matched_stop_when",
                marker=hit0,
                screens=scan_ledger.screen_count,
                pane_bounds=[round(v, 3) for v in pre_band] if pre_band else None,
                header=hdr0,
            )
            return ScanScrollResult(
                ok=True,
                steps_executed=0,
                stopped_reason="matched_stop_when",
                matched_marker=hit0,
                captured_screens=scan_ledger.screen_count,
                stitched_text=scan_ledger.render_ledger(max_chars=8000),
                final_frame=cur_frame,
                final_ocr_lines=prev_ocr,
                direction=dir_low,
            )

    steps_done = 0
    stalled = 0
    stopped_reason = "max_steps_reached"
    matched_marker = ""
    if steps_cap >= 200:
        brain.print(f"连续平滑采集：向{'上' if dir_low == 'up' else '下'}自动滚至边界（起点 {sx},{sy}）")
    else:
        brain.print(f"连续平滑采集：向{'上' if dir_low == 'up' else '下'}最多 {steps_cap} 屏（起点 {sx},{sy}）")

    for _ in range(steps_cap):
        if brain._stopping():
            stopped_reason = "interrupted"
            break
        yield_gate = getattr(brain, "yield_gate", None)
        if yield_gate is not None and yield_gate.is_yielding():
            await yield_gate.wait_clear(brain.killswitch)
            stopped_reason = "interrupted" if brain._stopping() else "user_intervened"
            break
        try:
            await actions.post([f"scroll {sx} {sy} 0 {signed_dy}"], cur_frame, space="norm1000")
        except UserYieldedError:
            if yield_gate is not None and yield_gate.is_yielding():
                await yield_gate.wait_clear(brain.killswitch)
            stopped_reason = "interrupted" if brain._stopping() else "user_intervened"
            break
        except Exception as exc:
            return ScanScrollResult(
                ok=(steps_done > 0),
                steps_executed=steps_done,
                stopped_reason="error",
                captured_screens=scan_ledger.screen_count,
                stitched_text=scan_ledger.render_ledger(max_chars=8000),
                final_frame=cur_frame,
                final_ocr_lines=prev_ocr,
                error=str(exc)[:180],
                direction=dir_low,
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

        if prev_ocr and cur_ocr:
            detected = _detect_pane_bounds_from_motion(prev_ocr, cur_ocr, sx, sy, win_info)
            if detected is not None:
                if pane_bounds is None:
                    pane_bounds = detected
                else:
                    refined = (
                        max(pane_bounds[0], detected[0]),
                        min(pane_bounds[1], detected[1]),
                        max(pane_bounds[2], detected[2]),
                        min(pane_bounds[3], detected[3]),
                    )
                    if (refined[1] - refined[0]) >= 0.22 and (refined[3] - refined[2]) >= 0.38:
                        pane_bounds = refined

        pane_prev = _filter_ocr_for_scroll_pane(prev_ocr, sx, sy, win_info, pane_bounds=pane_bounds) if prev_ocr else []
        pane_cur = _filter_ocr_for_scroll_pane(cur_ocr, sx, sy, win_info, pane_bounds=pane_bounds) if cur_ocr else []
        if not baseline_committed and baseline_ocr:
            base_filtered = _filter_ocr_for_scroll_pane(
                baseline_ocr, sx, sy, baseline_win_info, pane_bounds=pane_bounds
            )
            if base_filtered:
                hdr_base = _extract_pane_header(baseline_ocr, pane_bounds, baseline_win_info, sx=sx)
                scan_ledger.record(
                    baseline_frame,
                    base_filtered,
                    frontmost_app=baseline_app,
                    win_bounds=baseline_win_info["bounds_norm1000"] if baseline_win_info is not None else None,
                    scroll_dy=0,
                    section_label=hdr_base,
                    new_section=(scan_ledger.section_count == 0),
                )
            baseline_committed = True
        if cur_ocr:
            active_ledger.record(
                cur_frame,
                cur_ocr,
                frontmost_app=str(front_app),
                win_bounds=win_info["bounds_norm1000"] if win_info is not None else None,
                scroll_dy=signed_dy,
                new_section=False,
            )
        if pane_cur:
            hdr_cur = _extract_pane_header(cur_ocr, pane_bounds, win_info, sx=sx)
            scan_ledger.record(
                cur_frame,
                pane_cur,
                frontmost_app=str(front_app),
                win_bounds=win_info["bounds_norm1000"] if win_info is not None else None,
                scroll_dy=signed_dy,
                section_label=hdr_cur,
                new_section=False,
            )

        # Diff strictly on the scrolled pane so left-sidebar OCR jitter can NEVER create fake "added" lines!
        odiff = (
            diff_ocr_content(pane_prev, pane_cur)
            if (pane_prev and pane_cur)
            else {"changed": changed is not None, "added": []}
        )
        if not odiff["changed"]:
            stalled += 1
            if stalled >= 2 or (changed is None and stalled >= 1):
                stopped_reason = "boundary_reached"
                prev_ocr = cur_ocr or prev_ocr
                pane_prev = pane_cur or pane_prev
                break
        else:
            stalled = 0

        if markers and pane_cur:
            # Both odiff["added"] and pane_cur contain ONLY tokens from the scrolled pane!
            static_keys = scan_ledger._sections[-1]["static_keys"] if scan_ledger._sections else set()
            added_lines = [str(x) for x in (odiff.get("added") or [])]
            hit = (
                _match_stop_markers(added_lines, markers, allow_earlier_date=allow_earlier_date)
                if added_lines
                else ""
            )
            if dir_low == "up" and not hit and static_keys:
                hit = _match_stop_markers(
                    pane_cur,
                    markers,
                    exclude_keys=static_keys,
                    allow_earlier_date=allow_earlier_date,
                )
            if hit:
                matched_marker = hit
                stopped_reason = "matched_stop_when"
                prev_ocr = cur_ocr
                pane_prev = pane_cur
                break

        prev_ocr = cur_ocr or prev_ocr
        pane_prev = pane_cur or pane_prev

    if not baseline_committed and pane_prev:
        hdr_base = _extract_pane_header(baseline_ocr, pane_bounds, baseline_win_info, sx=sx)
        scan_ledger.record(
            baseline_frame,
            pane_prev,
            frontmost_app=baseline_app,
            win_bounds=baseline_win_info["bounds_norm1000"] if baseline_win_info is not None else None,
            scroll_dy=0,
            section_label=hdr_base,
            new_section=(scan_ledger.section_count == 0),
        )
    brain._log(
        "scan_scroll_done",
        direction=dir_low,
        steps=steps_done,
        reason=stopped_reason,
        marker=matched_marker,
        screens=scan_ledger.screen_count,
        pane_bounds=[round(v, 3) for v in pane_bounds] if pane_bounds else None,
        header=_extract_pane_header(prev_ocr, pane_bounds, win_info, sx=sx),
    )
    return ScanScrollResult(
        ok=True,
        steps_executed=steps_done,
        stopped_reason=stopped_reason,
        matched_marker=matched_marker,
        captured_screens=scan_ledger.screen_count,
        stitched_text=scan_ledger.render_ledger(max_chars=8000),
        final_frame=cur_frame,
        final_ocr_lines=prev_ocr,
        direction=dir_low,
    )
