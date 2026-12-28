"""Live input injection with Quartz CGEvent. Only used with --live.

Every event we post carries OUR_TAG in kCGEventSourceUserData so the
listen-only tap in `interrupt.py` can tell agent input from user input.
"""

from __future__ import annotations

import time
import threading
from collections import deque

from .events import OSEvent

OUR_TAG = 0x05C7D1FE  # "mydive" marker in kCGEventSourceUserData
_AGENT_POINTS: deque[tuple[float, float, float]] = deque(maxlen=64)
_AGENT_KEYS: deque[tuple[float, int]] = deque(maxlen=64)
_AGENT_POINTS_LOCK = threading.Lock()


def mark_agent_point(x: float, y: float) -> None:
    with _AGENT_POINTS_LOCK:
        _AGENT_POINTS.append((time.monotonic(), float(x), float(y)))


def is_recent_agent_point(x: float, y: float, *, window_s: float = 0.45, radius: float = 20.0) -> bool:
    now = time.monotonic()
    with _AGENT_POINTS_LOCK:
        while _AGENT_POINTS and now - _AGENT_POINTS[0][0] > window_s:
            _AGENT_POINTS.popleft()
        return any((x - px) ** 2 + (y - py) ** 2 <= radius * radius for _, px, py in _AGENT_POINTS)


def mark_agent_key(code: int) -> None:
    with _AGENT_POINTS_LOCK:
        _AGENT_KEYS.append((time.monotonic(), int(code)))


def is_recent_agent_key(code: int, *, window_s: float = 0.45) -> bool:
    now = time.monotonic()
    with _AGENT_POINTS_LOCK:
        while _AGENT_KEYS and now - _AGENT_KEYS[0][0] > window_s:
            _AGENT_KEYS.popleft()
        return any(key == int(code) for _, key in _AGENT_KEYS)


class QuartzBackend:
    name = "quartz"

    def __init__(self, *, background: bool = False, virtual_cursor: bool = False) -> None:
        import Quartz as Q

        self.Q = Q
        self.background = background
        self.virtual_cursor = virtual_cursor
        self.target_pid: int | None = None
        self.last_bg_point: tuple[float, float] | None = None
        state = Q.kCGEventSourceStatePrivate if background else Q.kCGEventSourceStateHIDSystemState
        self.source = Q.CGEventSourceCreate(state)
        # Let our events through even right after real user input.
        Q.CGEventSourceSetLocalEventsSuppressionInterval(self.source, 0.0)
        self.buttons_down: set[str] = set()
        self.down_codes: dict[str, int] = {}
        self.down_flags: dict[str, int] = {}  # layer modifiers each held key was pressed with
        self._layout_fp: tuple[str, ...] | None = None
        self._char_table: dict[str, tuple[int, int]] = {}

    def _tag(self, ev) -> None:
        self.Q.CGEventSetIntegerValueField(ev, self.Q.kCGEventSourceUserData, OUR_TAG)

    def _window_at(self, x: float, y: float, pid: int | None = None) -> tuple[int | None, int | None]:
        """Find (owner_pid, window_number) of the topmost normal window under (x, y)."""
        Q = self.Q
        my_pid = None
        try:
            import os
            my_pid = os.getpid()
        except Exception:
            pass
        info = Q.CGWindowListCopyWindowInfo(
            Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
            Q.kCGNullWindowID,
        ) or []
        fallback_wid: int | None = None
        for w in info:
            if int(w.get("kCGWindowLayer", 0) or 0) != 0:
                continue
            owner_pid = int(w.get("kCGWindowOwnerPID", 0) or 0)
            if not owner_pid or owner_pid == my_pid:
                continue
            owner_name = str(w.get("kCGWindowOwnerName", "") or "")
            if owner_name in ("MyDive", "Electron") and pid is None:
                continue
            wid = int(w.get("kCGWindowNumber", 0) or 0)
            b = w.get("kCGWindowBounds") or {}
            bx, by, bw, bh = float(b.get("X", 0)), float(b.get("Y", 0)), float(b.get("Width", 0)), float(b.get("Height", 0))
            if pid is not None and owner_pid != pid:
                continue
            if bx <= x <= bx + bw and by <= y <= by + bh:
                return owner_pid, wid
            if pid is not None and fallback_wid is None and bw > 50 and bh > 50:
                fallback_wid = wid
        return pid, fallback_wid

    def _fallback_target_pid(self) -> int | None:
        """Topmost normal on-screen window PID excluding MyDive/Electron."""
        Q = self.Q
        import os

        my_pid = os.getpid()
        info = Q.CGWindowListCopyWindowInfo(
            Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
            Q.kCGNullWindowID,
        ) or []
        for w in info:
            if int(w.get("kCGWindowLayer", 0) or 0) != 0:
                continue
            owner_pid = int(w.get("kCGWindowOwnerPID", 0) or 0)
            owner_name = str(w.get("kCGWindowOwnerName", "") or "")
            if not owner_pid or owner_pid == my_pid or owner_name in ("MyDive", "Electron"):
                continue
            b = w.get("kCGWindowBounds") or {}
            if float(b.get("Width", 0)) > 80 and float(b.get("Height", 0)) > 80:
                return owner_pid
        return None

    def _post(self, ev, flags: int, *, pid: int | None = None) -> None:
        Q = self.Q
        Q.CGEventSetFlags(ev, flags)
        self._tag(ev)
        if self.background:
            dst = pid or self.target_pid or self._fallback_target_pid()
            if dst:
                self.target_pid = int(dst)
                Q.CGEventPostToPid(int(dst), ev)
                return
        Q.CGEventPost(Q.kCGHIDEventTap, ev)

    def _cursor(self) -> tuple[float, float]:
        if self.background and self.last_bg_point is not None:
            return self.last_bg_point
        p = self.Q.CGEventGetLocation(self.Q.CGEventCreate(None))
        return float(p.x), float(p.y)

    def cursor_position(self) -> tuple[float, float] | None:
        try:
            return self._cursor()
        except Exception:
            return None

    def glide_to(
        self,
        tx: float,
        ty: float,
        *,
        speed: str = "normal",
        stop_check=None,
        on_step=None,
    ) -> bool:
        """SkyDive-style smooth pointer glide using OUR_TAG-stamped mouse_move events.

        Never freezes or decouples the physical mouse and never warps back afterward.
        Returns False immediately if `stop_check()` trips (e.g. user moved physical mouse).
        """
        if self.background:
            self.last_bg_point = (float(tx), float(ty))
            return True
        import math

        Q = self.Q
        sx, sy = self._cursor()
        dx, dy = float(tx) - sx, float(ty) - sy
        dist = math.hypot(dx, dy)
        if dist <= 6.0:
            if stop_check and stop_check():
                return False
            ev = Q.CGEventCreateMouseEvent(self.source, Q.kCGEventMouseMoved, (float(tx), float(ty)), Q.kCGMouseButtonLeft)
            mark_agent_point(float(tx), float(ty))
            self._post(ev, 0)
            self.last_bg_point = (float(tx), float(ty))
            if on_step:
                on_step(float(tx), float(ty))
            return True
        # Logarithmic duration calibrated like SkyDive TimedPointerMove (fast ~35ms, normal ~75ms, slow ~130ms)
        if speed == "fast":
            dur_s = min(0.048, (22.0 + 10.0 * math.log1p(dist / 80.0)) / 1000.0)
            steps = max(3, min(5, int(round(dur_s / 0.010))))
        else:
            base_ms = 55.0 if speed == "normal" else 95.0
            dur_s = min(0.18, (base_ms + 24.0 * math.log1p(dist / 80.0)) / 1000.0)
            steps = max(5, min(12, int(round(dur_s / 0.012))))
        dt = dur_s / steps
        for i in range(1, steps + 1):
            if stop_check and stop_check():
                return False
            # Smooth ease-out cubic
            t = i / steps
            eased = 1.0 - (1.0 - t) ** 3
            ix = sx + dx * eased
            iy = sy + dy * eased
            ev = Q.CGEventCreateMouseEvent(self.source, Q.kCGEventMouseMoved, (ix, iy), Q.kCGMouseButtonLeft)
            mark_agent_point(ix, iy)
            self._post(ev, 0)
            self.last_bg_point = (ix, iy)
            if on_step:
                on_step(ix, iy)
            if i < steps:
                time.sleep(dt)
        return True

    def _mouse_types(self, button: str):
        Q = self.Q
        return {
            "left": (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft),
            "right": (
                Q.kCGEventRightMouseDown,
                Q.kCGEventRightMouseUp,
                Q.kCGEventRightMouseDragged,
                Q.kCGMouseButtonRight,
            ),
            "middle": (
                Q.kCGEventOtherMouseDown,
                Q.kCGEventOtherMouseUp,
                Q.kCGEventOtherMouseDragged,
                Q.kCGMouseButtonCenter,
            ),
        }[button]

    def _probe_char(self, code: int, flags: int) -> str:
        """The character `code` types with `flags` on the active layout (never posted)."""
        from AppKit import NSEvent, NSEventTypeKeyDown

        probe = self.Q.CGEventCreateKeyboardEvent(self.source, code, True)
        self.Q.CGEventSetFlags(probe, flags)
        event = NSEvent.eventWithCGEvent_(probe)
        if not event or event.type() != NSEventTypeKeyDown:
            return ""
        return (event.characters() or "").lower()

    def _layout_table(self) -> dict[str, tuple[int, int]]:
        Q = self.Q
        layers = (
            0,
            Q.kCGEventFlagMaskShift,
            Q.kCGEventFlagMaskAlternate,
            Q.kCGEventFlagMaskShift | Q.kCGEventFlagMaskAlternate,
        )
        # Main keyboard keys only, across the plain, Shift and Option layers, so
        # ISO and non-US punctuation (which often needs Shift or Option)
        # resolves without falling back to numeric keypad codes.
        main_codes = (*range(51), 93, 94)
        table: dict[str, tuple[int, int]] = {}
        for flags in layers:
            for code in main_codes:
                ch = self._probe_char(code, flags)
                if len(ch) == 1 and ord(ch) >= 0x20 and ch not in table:
                    table[ch] = (code, flags)
        return table

    def character_stroke(self, key: str) -> tuple[int, int]:
        """(key code, layer flags) that type `key` on the active layout.

        Resolved without posting anything. Never substitutes ANSI positions
        when the layout cannot produce the character. The table is rebuilt
        when a fingerprint of the layout changes."""
        fp_codes = (0, 6, 10, 12, 24, 29, 30, 33, 43, 50)
        fp = tuple(self._probe_char(code, 0) for code in fp_codes)
        if fp != self._layout_fp or not self._char_table:
            self._char_table = self._layout_table()
            self._layout_fp = fp
        stroke = self._char_table.get(key)
        if stroke is None:
            raise ValueError("unavailable key in active layout")
        return stroke

    def post(self, e: OSEvent) -> None:
        Q = self.Q
        if e.kind == "sleep":
            time.sleep(e.ms / 1000.0)
            return
        if e.kind in {"mouse_move", "mouse_down", "mouse_up", "mouse_drag"}:
            x, y = (e.x, e.y) if e.x is not None else self._cursor()
            mark_agent_point(x, y)
            down_t, up_t, drag_t, btn = self._mouse_types(e.button)
            if e.kind == "mouse_move":
                etype = drag_t if self.buttons_down else Q.kCGEventMouseMoved
            elif e.kind == "mouse_down":
                etype = down_t
                self.buttons_down.add(e.button)
            elif e.kind == "mouse_up":
                etype = up_t
                self.buttons_down.discard(e.button)
            else:
                etype = drag_t
            ev = Q.CGEventCreateMouseEvent(self.source, etype, (x, y), btn)
            if e.kind in {"mouse_down", "mouse_up"}:
                Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, e.click_state)
            dst_pid = self.target_pid
            if self.background:
                hit_pid, wid = self._window_at(x, y, pid=None if e.kind == "mouse_down" else self.target_pid)
                if hit_pid:
                    dst_pid = hit_pid
                    self.target_pid = hit_pid
                if wid:
                    # kCGMouseEventWindowUnderMousePointer(ThatCanHandleThisEvent) = 91, 92
                    Q.CGEventSetIntegerValueField(ev, 91, int(wid))
                    Q.CGEventSetIntegerValueField(ev, 92, int(wid))
            self.last_bg_point = (x, y)
            self._post(ev, e.flags, pid=dst_pid)
            return
        if e.kind in {"key_down", "key_up"}:
            down = e.kind == "key_down"
            # A key goes up with the code and layer flags it went down with,
            # even if the layout changed while it was held.
            code = self.down_codes.get(e.key)
            extra = self.down_flags.get(e.key, 0)
            if code is None:
                code, extra = self.character_stroke(e.key) if len(e.key) == 1 else (e.keycode, 0)
            ev = Q.CGEventCreateKeyboardEvent(self.source, code, down)
            mark_agent_key(code)
            self._post(ev, e.flags | extra)
            if down:
                self.down_codes[e.key] = code
                self.down_flags[e.key] = extra
            else:
                self.down_codes.pop(e.key, None)
                self.down_flags.pop(e.key, None)
            return
        if e.kind == "unicode":
            for down in (True, False):
                mark_agent_key(0)
                ev = Q.CGEventCreateKeyboardEvent(self.source, 0, down)
                Q.CGEventKeyboardSetUnicodeString(ev, len(e.text.encode("utf-16-le")) // 2, e.text)
                self._post(ev, e.flags)
            time.sleep(0.004)
            return
        if e.kind == "scroll":
            # Smooth eased multi-tick pixel scrolling (~110-145ms) calibrated to ~38pt/line
            # so a standard half-screen scroll (dy=-7..-8 -> ~270-305pt) preserves ~45% viewport
            # overlap across frames (matching SkyDive's half-viewport overlap rhythm).
            import math

            total_py = int(round(e.dy * 38))
            total_px = int(round(e.dx * 38))
            mag = max(abs(e.dy), abs(e.dx))
            steps = max(8, min(12, mag + 2))
            weights = [math.sin(math.pi * (i + 0.5) / steps) for i in range(steps)]
            wsum = sum(weights) or 1.0

            def _split(total: int) -> list[int]:
                if not total:
                    return [0] * steps
                raw = [total * w / wsum for w in weights]
                ints = [int(round(v)) for v in raw]
                diff = total - sum(ints)
                if diff:
                    ints[steps // 2] += diff
                return ints

            ys = _split(total_py)
            xs = _split(total_px)

            dst_pid = self.target_pid
            hit_wid = None
            if self.background and e.x is not None and e.y is not None:
                hit_pid, hit_wid = self._window_at(e.x, e.y)
                if hit_pid:
                    dst_pid = hit_pid
                    self.target_pid = hit_pid
            elif not self.background and e.x is not None and e.y is not None:
                # Option C (SkyDive-style): pointer has already glided here via tagged mouse_move;
                # send one final tagged mouse_move so Qt/AppKit/Electron updates hovered scroll view
                # WITHOUT decoupling or freezing the user's physical mouse.
                mark_agent_point(e.x, e.y)
                mv = Q.CGEventCreateMouseEvent(self.source, Q.kCGEventMouseMoved, (float(e.x), float(e.y)), Q.kCGMouseButtonLeft)
                self._post(mv, e.flags)
                time.sleep(0.010)

            for idx in range(steps):
                sy, sx = ys[idx], xs[idx]
                if sy == 0 and sx == 0:
                    continue
                if e.x is not None and e.y is not None:
                    mark_agent_point(e.x, e.y)
                ev = Q.CGEventCreateScrollWheelEvent(self.source, Q.kCGScrollEventUnitPixel, 2, sy, sx)
                if e.x is not None and e.y is not None:
                    Q.CGEventSetLocation(ev, (float(e.x), float(e.y)))
                if self.background and hit_wid:
                    Q.CGEventSetIntegerValueField(ev, 91, int(hit_wid))
                    Q.CGEventSetIntegerValueField(ev, 92, int(hit_wid))
                self._post(ev, e.flags, pid=dst_pid)
                if idx < steps - 1:
                    time.sleep(0.011)
            return
        raise ValueError(f"unknown event kind {e.kind}")


class DryRunBackend:
    """Records events instead of posting them. Injects nothing."""

    name = "dry-run"

    def __init__(self) -> None:
        self.posted: list[OSEvent] = []

    def post(self, e: OSEvent) -> None:
        self.posted.append(e)
