"""Accessibility (AX) helpers: read the element under a point, press it.

Reading needs the Accessibility permission. All calls fail soft (return None)
so the agent keeps working from pixels when AX is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class AXElement:
    role: str = ""
    title: str = ""
    description: str = ""
    value: str = ""
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    ref: object = None

    def label(self) -> str:
        name = self.title or self.description or self.value
        name = (name or "").replace("\n", " ")[:60]
        return f"{self.role.removeprefix('AX') or 'element'} {name!r}".strip()


def _attr(AS, elem, name):
    try:
        err, val = AS.AXUIElementCopyAttributeValue(elem, name, None)
    except Exception:
        return None
    return val if err == 0 else None


def _describe(AS, elem) -> AXElement:
    out = AXElement(ref=elem)
    for field, attr in (
        ("role", "AXRole"),
        ("title", "AXTitle"),
        ("description", "AXDescription"),
        ("value", "AXValue"),
    ):
        v = _attr(AS, elem, attr)
        if isinstance(v, (str, int, float)):
            setattr(out, field, str(v))
    pos = _attr(AS, elem, "AXPosition")
    size = _attr(AS, elem, "AXSize")
    try:
        if pos is not None:
            ok, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
            if ok:
                out.x, out.y = float(p.x), float(p.y)
        if size is not None:
            ok, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
            if ok:
                out.w, out.h = float(s.width), float(s.height)
    except Exception:
        pass
    return out


def element_chain(gx: float, gy: float, depth: int = 4) -> list[AXElement]:
    """The element at a global point plus up to `depth` ancestors."""
    try:
        import ApplicationServices as AS
    except Exception:
        return []
    try:
        system = AS.AXUIElementCreateSystemWide()
        err, elem = AS.AXUIElementCopyElementAtPosition(system, gx, gy, None)
    except Exception:
        return []
    if err != 0 or elem is None:
        return []
    chain = [_describe(AS, elem)]
    cur = elem
    for _ in range(depth):
        cur = _attr(AS, cur, "AXParent")
        if cur is None:
            break
        d = _describe(AS, cur)
        if d.role in {"AXApplication"}:
            break
        chain.append(d)
    return chain


def press(element: AXElement) -> bool:
    """AXPress the element (live mode only). True on success."""
    try:
        import ApplicationServices as AS

        return AS.AXUIElementPerformAction(element.ref, "AXPress") == 0
    except Exception:
        return False


def is_trusted() -> bool:
    try:
        import ApplicationServices as AS

        return bool(AS.AXIsProcessTrusted())
    except Exception:
        return False


def front_pid() -> int | None:
    """Query AX directly; NSWorkspace can cache focus in a headless bridge."""
    import ApplicationServices as AS

    if not AS.AXIsProcessTrusted():
        return None
    focused = _attr(AS, AS.AXUIElementCreateSystemWide(), AS.kAXFocusedApplicationAttribute)
    if focused is not None:
        err, pid = AS.AXUIElementGetPid(focused, None)
        if err == 0 and pid:
            return int(pid)
    # Some Cocoa windows expose no focused AX application until their
    # first input event. Query LaunchServices instead of a cached workspace.
    from .focus import MacFrontApp

    return MacFrontApp().front_pid()


def scan_front_elements(display, width: int, height: int, *, limit: int = 120, budget_s: float = 0.20) -> list[dict]:
    """Scan interactive/labeled accessibility elements of the frontmost macOS app
    and project their bounds onto screenshot pixels (width x height)."""
    import time

    try:
        import ApplicationServices as AS
        pid = front_pid()
    except Exception:
        return []
    if pid is None:
        return []
    ax_app = AS.AXUIElementCreateApplication(pid)
    root = _attr(AS, ax_app, "AXFocusedWindow") or _attr(AS, ax_app, "AXMainWindow")
    if root is None:
        wins = _attr(AS, ax_app, "AXWindows")
        root = wins[0] if wins else None
    if root is None:
        return []

    from ..elements import ACTIONABLE

    ox, oy = float(getattr(display, "x", 0.0)), float(getattr(display, "y", 0.0))
    w_pt = max(1.0, float(getattr(display, "width_pt", width)))
    h_pt = max(1.0, float(getattr(display, "height_pt", height)))
    sx, sy = width / w_pt, height / h_pt

    results: list[dict] = []
    queue: list[tuple[object, int]] = [(root, 0)]
    visited = 0
    max_visit = 500
    deadline = time.perf_counter() + budget_s

    while queue and len(results) < limit and visited < max_visit and time.perf_counter() < deadline:
        elem, depth = queue.pop(0)
        visited += 1
        role = _attr(AS, elem, "AXRole")
        role_s = str(role) if isinstance(role, str) else ""
        if role_s == "AXTextField" and _attr(AS, elem, "AXSubrole") == "AXSecureTextField":
            continue
        if role_s in ACTIONABLE or (role_s == "AXStaticText" and depth <= 6):
            pos = _attr(AS, elem, "AXPosition")
            size = _attr(AS, elem, "AXSize")
            if pos is not None and size is not None:
                try:
                    ok1, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
                    ok2, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
                except Exception:
                    ok1 = ok2 = False
                if ok1 and ok2 and s.width >= 4 and s.height >= 4:
                    px = int(round((float(p.x) - ox) * sx))
                    py = int(round((float(p.y) - oy) * sy))
                    pw = max(1, int(round(float(s.width) * sx)))
                    ph = max(1, int(round(float(s.height) * sy)))
                    cx, cy = px + pw // 2, py + ph // 2
                    if 0 <= cx < width and 0 <= cy < height:
                        title = _attr(AS, elem, "AXTitle")
                        desc = _attr(AS, elem, "AXDescription")
                        placeholder = _attr(AS, elem, "AXPlaceholderValue")
                        val = _attr(AS, elem, "AXValue")
                        ident = _attr(AS, elem, "AXIdentifier")
                        enabled = _attr(AS, elem, "AXEnabled")
                        if role_s in ACTIONABLE or title or desc or (isinstance(val, str) and val.strip()):
                            item: dict = {
                                "n": len(results) + 1,
                                "role": role_s,
                                "x": max(0, px),
                                "y": max(0, py),
                                "w": pw,
                                "h": ph,
                            }
                            if isinstance(title, str) and title.strip():
                                item["title"] = title.strip()[:120]
                            if isinstance(desc, str) and desc.strip():
                                item["label"] = desc.strip()[:120]
                            if isinstance(placeholder, str) and placeholder.strip():
                                item["placeholder"] = placeholder.strip()[:120]
                            if isinstance(val, str) and val.strip():
                                item["value"] = val.strip()[:120]
                            if isinstance(ident, str) and ident.strip():
                                item["id"] = ident.strip()[:80]
                            if role_s in ("AXTextField", "AXSearchField", "AXTextArea", "AXComboBox"):
                                item["focused"] = bool(_attr(AS, elem, "AXFocused"))
                            if enabled is not None and not bool(enabled):
                                item["enabled"] = False
                            if role_s != "AXStaticText" or item.get("title") or item.get("label") or item.get("value"):
                                results.append(item)
        if depth < 10:
            children = _attr(AS, elem, "AXVisibleChildren") or _attr(AS, elem, "AXChildren")
            if children:
                for child in list(children)[:60]:
                    queue.append((child, depth + 1))
    return results if front_pid() == pid else []


class LiveAXElementStore:
    """On-demand macOS accessibility ElementStore compatible with Brain."""

    def __init__(self, display) -> None:
        from ..elements import ElementStore

        self._store = ElementStore()
        self._display = display

    @property
    def latest(self):
        return self._store.latest

    def for_frame(self, width: int, height: int):
        return self._store.for_frame(width, height)

    async def wait_for(self, seq: int, width: int, height: int, timeout: float = 0.35):
        import asyncio
        import sys
        from ..elements import parse_table

        budget = min(0.20, max(0.08, timeout - 0.10))
        try:
            async with asyncio.timeout(max(0.25, timeout)):
                scan = scan_front_elements
                if sys.platform == "win32":
                    from .uia import scan_front_elements as scan
                els = await asyncio.to_thread(scan, self._display, width, height, budget_s=budget)
            if els:
                table = parse_table(
                    {"table": f"ax-{seq}", "frame_seq": seq, "frame": [width, height], "elements": els}
                )
                self._store.put(table)
                return table
        except Exception:
            pass
        return None  # The current scan failed or is empty; do not reuse a previous window.
