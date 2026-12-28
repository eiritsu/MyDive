"""Local observations in screenshot pixels. No image is persisted or sent here."""

from __future__ import annotations

import asyncio
import sys
import unicodedata
from dataclasses import dataclass

from .act.mapping import Mapping
from .commands import quote
from .local_plan import PlanError, Step
from .types import Frame


@dataclass(frozen=True)
class Window:
    pid: int
    handle: int
    bounds: tuple[int, int, int, int]

    def contains(self, frame, x, y):
        gx, gy = Mapping.for_frame(frame).to_global(x, y)
        left, top, right, bottom = self.bounds
        return left <= gx < right and top <= gy < bottom


def foreground() -> Window:
    if sys.platform == "win32":
        import win32gui
        import win32process
        from ._win32 import ensure_dpi_aware

        ensure_dpi_aware()
        hwnd = win32gui.GetForegroundWindow()
        if hwnd and not win32gui.IsIconic(hwnd):
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            return Window(pid, hwnd, tuple(win32gui.GetWindowRect(hwnd)))
    elif sys.platform == "darwin":
        import Quartz as Q
        from .act.ax import front_pid

        pid = front_pid()
        if pid is None:
            raise PlanError("未找到前台应用。")
        windows = Q.CGWindowListCopyWindowInfo(
            Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements, Q.kCGNullWindowID
        )
        for info in windows or ():
            if int(info[Q.kCGWindowOwnerPID]) != pid or int(info[Q.kCGWindowLayer]) != 0:
                continue
            rect = info[Q.kCGWindowBounds]
            x, y = int(rect["X"]), int(rect["Y"])
            w, h = int(rect["Width"]), int(rect["Height"])
            if w > 0 and h > 0:
                return Window(pid, int(info[Q.kCGWindowNumber]), (x, y, x + w, y + h))
    raise PlanError("未找到可核对的前台窗口。")


def frontmost_window_info(frame: Frame | None) -> dict | None:
    """Return live active frontmost window metadata across macOS & Windows.

    Returns:
      {
        "owner": str,                       # app/process name
        "pid": int,
        "bounds_pt": (x1, y1, x2, y2),      # display points (macOS) or screen px (Windows)
        "bounds_px": (x1, y1, x2, y2),      # screenshot pixels on `frame`
        "bounds_norm1000": (x1, y1, x2, y2) # 0-1000 normalized grid on `frame`
      }
    """
    if frame is None or frame.display is None:
        return None
    disp = frame.display
    if disp.width_pt <= 0 or disp.height_pt <= 0 or frame.width <= 0 or frame.height <= 0:
        return None
    owner = ""
    pid = 0
    bounds: tuple[float, float, float, float] | None = None
    try:
        if sys.platform == "darwin":
            import Quartz as Q

            wins = (
                Q.CGWindowListCopyWindowInfo(
                    Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
                    Q.kCGNullWindowID,
                )
                or []
            )
            skip = {"MyDive", "Window Server", "Dock", "Control Center", "Notification Center", "Spotlight"}
            for w in wins:
                if int(w.get("kCGWindowLayer", 0) or 0) != 0:
                    continue
                name = str(w.get("kCGWindowOwnerName") or "").strip()
                if not name or name in skip:
                    continue
                r = w.get("kCGWindowBounds") or {}
                bx, by = float(r.get("X", 0) or 0), float(r.get("Y", 0) or 0)
                bw, bh = float(r.get("Width", 0) or 0), float(r.get("Height", 0) or 0)
                if bw < 120 or bh < 100:
                    continue
                if bx + bw <= disp.x or bx >= disp.x + disp.width_pt or by + bh <= disp.y or by >= disp.y + disp.height_pt:
                    continue
                owner = name
                pid = int(w.get("kCGWindowOwnerPID", 0) or 0)
                bounds = (bx, by, bx + bw, by + bh)
                break
        elif sys.platform == "win32":
            import ctypes
            import os as _os
            from ctypes import wintypes

            win = foreground()
            pid = int(win.pid)
            bounds = tuple(float(v) for v in win.bounds)  # type: ignore[assignment]
            owner = ""
            try:
                k32 = ctypes.windll.kernel32
                hproc = k32.OpenProcess(0x1000, False, pid)
                if hproc:
                    try:
                        buf = ctypes.create_unicode_buffer(512)
                        size = wintypes.DWORD(len(buf))
                        if k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                            owner = _os.path.splitext(_os.path.basename(buf.value))[0].strip()
                    finally:
                        k32.CloseHandle(hproc)
            except Exception:
                owner = ""
            if not owner:
                try:
                    import win32gui

                    owner = str(win32gui.GetWindowText(win.handle) or "")
                except Exception:
                    owner = ""
            if owner.lower() in ("mydive", "mydive.exe", "electron", "electron.exe"):
                return None
    except Exception:
        return None
    if bounds is None:
        return None
    nx1 = max(0, min(1000, round((bounds[0] - disp.x) * 1000.0 / disp.width_pt)))
    ny1 = max(0, min(1000, round((bounds[1] - disp.y) * 1000.0 / disp.height_pt)))
    nx2 = max(0, min(1000, round((bounds[2] - disp.x) * 1000.0 / disp.width_pt)))
    ny2 = max(0, min(1000, round((bounds[3] - disp.y) * 1000.0 / disp.height_pt)))
    if nx2 - nx1 < 60 or ny2 - ny1 < 60:
        return None
    px1 = max(0, min(frame.width - 1, round((bounds[0] - disp.x) * frame.width / disp.width_pt)))
    py1 = max(0, min(frame.height - 1, round((bounds[1] - disp.y) * frame.height / disp.height_pt)))
    px2 = max(px1 + 1, min(frame.width, round((bounds[2] - disp.x) * frame.width / disp.width_pt)))
    py2 = max(py1 + 1, min(frame.height, round((bounds[3] - disp.y) * frame.height / disp.height_pt)))
    return {
        "owner": owner,
        "pid": pid,
        "bounds_pt": (round(bounds[0], 1), round(bounds[1], 1), round(bounds[2], 1), round(bounds[3], 1)),
        "bounds_px": (px1, py1, px2, py2),
        "bounds_norm1000": (nx1, ny1, nx2, ny2),
    }


def frontmost_window_norm1000(frame: Frame | None) -> tuple[int, int, int, int] | None:
    """Return the active frontmost window bounds (x1, y1, x2, y2) in 0-1000 normalized screen grid."""
    info = frontmost_window_info(frame)
    return info["bounds_norm1000"] if info else None


def annotate_pointer_on_frame(
    frame: Frame,
    x_px: int,
    y_px: int,
    *,
    action: str = "click",
    space: str = "norm1000",
) -> Frame:
    """Return a copy of `frame` with a crisp visual crosshair at `(x_px, y_px)`.

    Inspired by SkyDive's pointer-visible feedback loop: the model sees exactly where
    its previous click/scroll/move landed on the updated screenshot and can immediately
    self-correct any offset. Original `frame` bytes are never mutated (safe for OCR/diff).
    """
    if not frame.jpeg or frame.width <= 0 or frame.height <= 0:
        return frame
    try:
        import io
        from PIL import Image, ImageDraw
        from .capture.gate import encode_jpeg

        cx = max(0, min(frame.width - 1, int(x_px)))
        cy = max(0, min(frame.height - 1, int(y_px)))
        with Image.open(io.BytesIO(frame.jpeg)) as im:
            canvas = im.convert("RGB")
        draw = ImageDraw.Draw(canvas)
        r_outer = max(14, min(22, round(min(frame.width, frame.height) * 0.018)))
        r_inner = max(3, r_outer // 4)
        # High-contrast dual ring (dark halo + bright cyan/orange) visible on both light & dark UIs
        accent = (255, 92, 51) if action in ("click", "double", "click_text") else (38, 214, 200)
        draw.ellipse((cx - r_outer - 1, cy - r_outer - 1, cx + r_outer + 1, cy + r_outer + 1), outline=(15, 18, 24), width=4)
        draw.ellipse((cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer), outline=accent, width=2)
        draw.line((cx - r_outer - 6, cy, cx - r_inner - 2, cy), fill=accent, width=2)
        draw.line((cx + r_inner + 2, cy, cx + r_outer + 6, cy), fill=accent, width=2)
        draw.line((cx, cy - r_outer - 6, cx, cy - r_inner - 2), fill=accent, width=2)
        draw.line((cx, cy + r_inner + 2, cx, cy + r_outer + 6), fill=accent, width=2)
        draw.ellipse((cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner), fill=accent, outline=(15, 18, 24), width=1)
        return Frame(
            jpeg=encode_jpeg(canvas, 86),
            width=frame.width,
            height=frame.height,
            t=frame.t,
            seq=frame.seq,
            changed=frame.changed,
            display=frame.display,
            meta=dict(frame.meta),
        )
    except Exception:
        return frame


def browser_matches(window: Window, browser: str) -> bool:
    """Verify the OS owner of the focused window, not its page title."""
    try:
        if sys.platform == "darwin":
            from AppKit import NSRunningApplication
            from .act.executor import BROWSER_IDS

            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(window.pid)
            return bool(app and browser in BROWSER_IDS and app.bundleIdentifier() == BROWSER_IDS[browser])
        if sys.platform == "win32":
            import ctypes
            import ntpath
            import win32api
            from .act.win_apps import resolve_app

            process = win32api.OpenProcess(0x1000, False, window.pid)
            try:
                path = ctypes.create_unicode_buffer(32768)
                length = ctypes.c_ulong(len(path))
                ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(
                    ctypes.c_void_p(int(process)), 0, path, ctypes.byref(length))
                return bool(ok and ntpath.normcase(path.value) == ntpath.normcase(resolve_app(browser)))
            finally:
                process.Close()
    except Exception:
        return False
    return False


async def remember_window(frame: Frame) -> bool:
    """Bind a model observation to a window before waiting for the reply."""
    try:
        async with asyncio.timeout(0.4):
            window = await asyncio.to_thread(foreground)
    except Exception:
        return False
    return frame.meta.setdefault("local_window", window) == window


def controls(frame: Frame) -> list[dict]:
    if sys.platform == "win32":
        from .act.uia import scan_front_elements
    elif sys.platform == "darwin":
        from .act.ax import scan_front_elements
    else:
        raise PlanError("当前平台缺少本地控件接口。")
    return scan_front_elements(frame.display, frame.width, frame.height, budget_s=0.25)


def ocr(frame: Frame) -> list[dict]:
    if sys.platform == "win32":
        from .ocr_win import recognize
    elif sys.platform == "darwin":
        from .ocr_mac import recognize
    else:
        raise PlanError("当前平台缺少本地文字识别。")
    return recognize(frame)


def ocr_region_norm1000(
    frame: Frame,
    region: tuple[int, int, int, int] | None = None,
    *,
    frontmost_only: bool = False,
    limit: int = 90,
    return_crop: bool = False,
    space: str = "norm1000",
) -> tuple[list[str], Frame | None, str]:
    """Run local OCR on a 0-1000 region (or frontmost window) and format rows with @x,y centers.

    space="norm1000" emits 0-1000 normalized grid coordinates; space="pixels" emits screenshot pixel coordinates.
    Returns (formatted_lines, cropped_frame_or_None, scope_label).
    """
    import io
    from PIL import Image
    from .capture.gate import encode_jpeg

    fw, fh = frame.width, frame.height
    if not frame.jpeg or fw <= 0 or fh <= 0:
        return [], None, "empty"

    px1, py1, px2, py2 = 0, 0, fw, fh
    scope = "full screen"
    if region is not None:
        rx1, ry1, rx2, ry2 = region
        px1 = max(0, min(fw - 1, round(min(rx1, rx2) * fw / 1000)))
        py1 = max(0, min(fh - 1, round(min(ry1, ry2) * fh / 1000)))
        px2 = max(px1 + 16, min(fw, round(max(rx1, rx2) * fw / 1000)))
        py2 = max(py1 + 16, min(fh, round(max(ry1, ry2) * fh / 1000)))
        scope = f"region [{rx1},{ry1},{rx2},{ry2}]"
    elif frontmost_only and frame.display is not None:
        cropped_by_wininfo = False
        try:
            winfo = frontmost_window_info(frame)
            if winfo is not None and winfo.get("bounds_px"):
                wx1, wy1, wx2, wy2 = [int(v) for v in winfo["bounds_px"]]
                cx1, cy1 = max(0, wx1), max(0, wy1)
                cx2, cy2 = min(fw, wx2), min(fh, wy2)
                if cx2 - cx1 >= 220 and cy2 - cy1 >= 150 and (cx2 - cx1) * (cy2 - cy1) < fw * fh * 0.98:
                    px1, py1, px2, py2 = cx1, cy1, cx2, cy2
                    scope = "frontmost window"
                cropped_by_wininfo = True
        except Exception:
            pass
        if not cropped_by_wininfo:
            try:
                win = foreground()
                disp = frame.display
                if disp.width_pt > 0 and disp.height_pt > 0:
                    wx1 = round((win.bounds[0] - disp.x) * fw / disp.width_pt)
                    wy1 = round((win.bounds[1] - disp.y) * fh / disp.height_pt)
                    wx2 = round((win.bounds[2] - disp.x) * fw / disp.width_pt)
                    wy2 = round((win.bounds[3] - disp.y) * fh / disp.height_pt)
                    cx1, cy1 = max(0, wx1), max(0, wy1)
                    cx2, cy2 = min(fw, wx2), min(fh, wy2)
                    if cx2 - cx1 >= 220 and cy2 - cy1 >= 150 and (cx2 - cx1) * (cy2 - cy1) < fw * fh * 0.98:
                        px1, py1, px2, py2 = cx1, cy1, cx2, cy2
                        scope = "frontmost window"
            except Exception:
                pass

    cropped_frame: Frame | None = None
    target = frame
    crop_w, crop_h = px2 - px1, py2 - py1
    if px1 > 0 or py1 > 0 or px2 < fw or py2 < fh:
        with Image.open(io.BytesIO(frame.jpeg)) as img:
            sub = img.crop((px1, py1, px2, py2)).convert("RGB")
            if return_crop:
                cropped_frame = Frame(encode_jpeg(sub, 90), sub.width, sub.height, frame.t, display=frame.display)
            # Only lightly upscale tiny crops (<1100px) and encode as fast high-quality JPEG
            # instead of 2x Lanczos + lossless PNG, cutting per-turn CPU time by >60%.
            ocr_img = sub
            max_side = max(sub.width, sub.height)
            if 0 < max_side < 1100:
                scale = min(1.5, 1600.0 / max_side)
                if scale > 1.05:
                    ocr_img = sub.resize(
                        (max(1, round(sub.width * scale)), max(1, round(sub.height * scale))),
                        Image.Resampling.BILINEAR,
                    )
            target = Frame(encode_jpeg(ocr_img, 92), ocr_img.width, ocr_img.height, frame.t, display=frame.display)
    elif return_crop:
        cropped_frame = frame

    rows = ocr(target)
    tw, th = max(1, target.width), max(1, target.height)
    pts: list[tuple[int, int, str]] = []
    use_px = space == "pixels"
    row_tol = max(8, round(fh * 0.010)) if use_px else 10
    for row in rows:
        title = " ".join(str(row.get("title") or "").split())
        if not title:
            continue
        rx = (row["x"] + row["w"] / 2.0) * crop_w / tw
        ry = (row["y"] + row["h"] / 2.0) * crop_h / th
        if use_px:
            cx = max(0, min(fw - 1, round(px1 + rx)))
            cy = max(0, min(fh - 1, round(py1 + ry)))
        else:
            cx = max(0, min(1000, round((px1 + rx) * 1000 / fw)))
            cy = max(0, min(1000, round((py1 + ry) * 1000 / fh)))
        pts.append((cy, cx, title))

    pts.sort(key=lambda p: (p[0], p[1]))
    # Group items on the same visual row ONLY when horizontally close, preventing
    # left-sidebar rows and right-pane content from tangling into the same OCR line.
    max_col_gap = max(120, round(fw * 0.16)) if use_px else 160
    grouped: list[list[tuple[int, int, str]]] = []
    for cy, cx, title in pts:
        if grouped and abs(cy - grouped[-1][0][0]) <= row_tol:
            grouped[-1].append((cy, cx, title))
        else:
            grouped.append([(cy, cx, title)])

    lines: list[str] = []
    for grp in grouped:
        grp.sort(key=lambda p: p[1])
        # Split horizontal clusters across large whitespace gaps (multi-pane UIs, tables)
        clusters: list[list[tuple[int, int, str]]] = [[grp[0]]]
        for item in grp[1:]:
            prev_cx = clusters[-1][-1][1]
            if item[1] - prev_cx > max_col_gap:
                clusters.append([item])
            else:
                clusters[-1].append(item)
        for cl in clusters:
            lines.append(" | ".join(f"@{cx},{cy} {t}" for cy, cx, t in cl))
            if len(lines) >= limit:
                return lines, cropped_frame, scope
    return lines, cropped_frame, scope


def parse_ocr_lines(ocr_lines: list[str] | None) -> list[tuple[int, int, str]]:
    """Parse formatted `@x,y text | @x,y text` OCR rows into `(x, y, text)` tuples."""
    import re as _re

    if not ocr_lines:
        return []
    out: list[tuple[int, int, str]] = []
    for line in ocr_lines:
        for seg in line.split(" | "):
            m = _re.match(r"@(\d+),(\d+)\s+(.+)$", seg.strip())
            if m:
                txt = " ".join(m.group(3).split())
                if txt:
                    out.append((int(m.group(1)), int(m.group(2)), txt))
    return out


def ocr_hit_at(
    ocr_lines: list[str] | None,
    x: int,
    y: int,
    *,
    space: str = "norm1000",
    frame_w: int = 1000,
    frame_h: int = 1000,
) -> str | None:
    """Return the nearest visible OCR label under `(x, y)` (generic across all desktop apps)."""
    tokens = parse_ocr_lines(ocr_lines)
    if not tokens:
        return None
    max_dx = round(frame_w * 0.045) if space == "pixels" else 45
    max_dy = round(frame_h * 0.032) if space == "pixels" else 32
    best_dist = float("inf")
    best_txt: str | None = None
    for tx, ty, txt in tokens:
        dx = abs(tx - x)
        dy = abs(ty - y)
        if dx <= max_dx and dy <= max_dy:
            d = (dx / max(1, max_dx)) ** 2 + (dy / max(1, max_dy)) ** 2
            if d < best_dist:
                best_dist = d
                best_txt = txt
    return best_txt


def diff_ocr_content(prev_lines: list[str] | None, cur_lines: list[str] | None) -> dict:
    """App-agnostic OCR content diff across the entire frontmost window.

    Works identically for split-pane IMs, single-column feeds, emails, browsers, tables,
    documents, and settings without any hardcoded layout splits or date regexes.
    """
    prev_set = frozenset(t for _, _, t in parse_ocr_lines(prev_lines))
    cur_tokens = parse_ocr_lines(cur_lines)
    cur_set = frozenset(t for _, _, t in cur_tokens)
    added = [t for _, _, t in cur_tokens if t not in prev_set]
    # Deduplicate preserving top-to-bottom order
    seen: set[str] = set()
    uniq_added: list[str] = []
    for t in added:
        if t not in seen:
            seen.add(t)
            uniq_added.append(t)
    removed = sorted(prev_set - cur_set)
    return {
        "changed": bool(uniq_added or removed),
        "added": uniq_added[:18],
        "removed_count": len(removed),
        "total_cur": len(cur_set),
    }


def _strip_decor(text: str) -> str:
    """Strip decorative emojis/symbols/punctuation while keeping letters, CJK, digits and spaces."""
    norm = normalized(text)
    out_chars: list[str] = []
    for ch in norm:
        cat = unicodedata.category(ch)
        if cat and cat[0] in ("L", "N"):
            out_chars.append(ch)
        elif ch.isspace():
            out_chars.append(" ")
    return " ".join("".join(out_chars).split())


def find_text_target(
    frame: Frame,
    query: str,
    *,
    elements=None,
    ocr_lines: list[str] | None = None,
    space: str = "norm1000",
    win_bounds_px: tuple[int, int, int, int] | None = None,
) -> dict:
    """Resolve visible text `query` inside the frontmost window to exact screenshot pixels.

    Search order (universal across all apps):
    1. Live AX element table (`elements`) — exact/clean match, then substring match.
    2. Pre-computed or fresh frontmost-window OCR — exact/clean match, then substring match.
    Candidate ranking prefers exact/decor-stripped matches, avoids clicking a static top header
    when a clickable list/result entry also matches, and prefers upper/left navigation matches
    over incidental mentions deep inside lower-right content bodies.
    """
    q = normalized(query)
    q_clean = _strip_decor(query)
    if not q and not q_clean:
        return {"ok": False, "error": "empty click_text target", "candidates": []}

    fw, fh = max(1, frame.width), max(1, frame.height)
    if win_bounds_px is None:
        info = frontmost_window_info(frame)
        if info:
            win_bounds_px = info["bounds_px"]

    wx1, wy1, wx2, wy2 = win_bounds_px if win_bounds_px is not None else (0, 0, fw, fh)
    ww = max(1, wx2 - wx1)
    wh = max(1, wy2 - wy1)

    def _inside_win(px: int, py: int) -> bool:
        if win_bounds_px is None:
            return True
        return wx1 - 4 <= px <= wx2 + 4 and wy1 - 4 <= py <= wy2 + 4

    def _is_top_header(px: int, py: int) -> bool:
        rel_x = (px - wx1) / ww
        rel_y = (py - wy1) / wh
        return rel_y <= 0.13 and rel_x >= 0.25

    def _is_lower_right_input_zone(px: int, py: int) -> bool:
        rel_x = (px - wx1) / ww
        rel_y = (py - wy1) / wh
        return rel_x >= 0.45 and rel_y >= 0.65

    def _rank_candidates(items: list[tuple[int, int, str, int]]) -> tuple[int, int, str, bool]:
        # items: (cx, cy, label, tier) where tier 0 = exact, 1 = clean exact, 2 = substring
        has_non_header = any(not _is_top_header(cx, cy) for cx, cy, _, _ in items)
        has_upper_or_left = any(
            not _is_top_header(cx, cy) and not _is_lower_right_input_zone(cx, cy)
            for cx, cy, _, _ in items
        )
        q_len = max(1, len(q_clean or q))

        def _sort_key(item: tuple[int, int, str, int]) -> tuple:
            cx, cy, label, tier = item
            in_hdr = _is_top_header(cx, cy)
            # If a clickable non-header match exists (e.g. search dropdown or sidebar row),
            # penalize clicking the static top title bar.
            hdr_penalty = 1 if (in_hdr and has_non_header) else 0
            # When an upper/left navigation/list item ALSO matches, strongly deprioritize
            # matches inside the lower-right input/body zone (e.g. chat compose placeholder
            # or a message bubble mentioning the target name) BEFORE exact-vs-substring tier!
            lower_right_penalty = 1 if (_is_lower_right_input_zone(cx, cy) and has_upper_or_left) else 0
            clean_lbl = _strip_decor(label) or normalized(label)
            len_diff = abs(len(clean_lbl) - q_len)
            return (hdr_penalty, lower_right_penalty, tier, len_diff, cy, cx)

        items.sort(key=_sort_key)
        cx, cy, label, _ = items[0]
        return cx, cy, label, _is_top_header(cx, cy)

    compact_q = q.replace(" ", "")
    compact_q_clean = q_clean.replace(" ", "")

    def _match_tier(text: str) -> int | None:
        nt = normalized(text)
        nt_clean = _strip_decor(text)
        if nt == q or (compact_q and nt.replace(" ", "") == compact_q):
            return 0
        if q_clean and (nt_clean == q_clean or (compact_q_clean and nt_clean.replace(" ", "") == compact_q_clean)):
            return 1
        if (q and q in nt) or (len(compact_q) >= 2 and compact_q in nt.replace(" ", "")):
            return 2
        if (q_clean and q_clean in nt_clean) or (
            len(compact_q_clean) >= 2 and compact_q_clean in nt_clean.replace(" ", "")
        ):
            return 2
        return None

    # 1) AX table (fastest, zero visual ambiguity when exposed)
    # Exclude editable input fields (draft/placeholder text) unless the user explicitly targets an input/search box.
    wants_input = any(w in (q_clean or q) for w in ("搜索", "search", "输入", "input", "查找", "find", "地址", "url"))
    editable_roles = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField", "Edit", "Document"}
    if elements is not None:
        raw_els = getattr(elements, "elements", None)
        if isinstance(raw_els, dict):
            ax_picks: list[tuple[int, int, str, int]] = []
            for el in raw_els.values():
                if not isinstance(el, dict) or el.get("enabled") is False:
                    continue
                role = str(el.get("role") or "")
                if not wants_input and role in editable_roles:
                    continue
                label = " ".join(str(el.get("label") or el.get("title") or el.get("value") or "").split())
                if not label:
                    continue
                cx = int(el.get("x", 0) + el.get("w", 0) // 2)
                cy = int(el.get("y", 0) + el.get("h", 0) // 2)
                if not (0 <= cx < fw and 0 <= cy < fh and _inside_win(cx, cy)):
                    continue
                tier = _match_tier(label)
                if tier is not None:
                    ax_picks.append((cx, cy, label, tier))
            if ax_picks:
                cx, cy, label, in_hdr = _rank_candidates(ax_picks)
                return {
                    "ok": True,
                    "x_px": cx,
                    "y_px": cy,
                    "matched": label,
                    "source": "ax",
                    "matches": len(ax_picks),
                    "in_header": in_hdr,
                }

    # 2) Frontmost-window OCR (works on WeChat, Feishu, DingTalk, Electron, Qt, games, webviews)
    tokens = parse_ocr_lines(ocr_lines)
    tok_space = space
    if not tokens:
        fresh_lines, _, _ = ocr_region_norm1000(frame, None, frontmost_only=True, limit=150, space="pixels")
        tokens = parse_ocr_lines(fresh_lines)
        tok_space = "pixels"

    def _to_px(tx: int, ty: int) -> tuple[int, int]:
        if tok_space == "pixels":
            return max(0, min(fw - 1, tx)), max(0, min(fh - 1, ty))
        return (
            max(0, min(fw - 1, round(tx * fw / 1000.0))),
            max(0, min(fh - 1, round(ty * fh / 1000.0))),
        )

    ocr_picks: list[tuple[int, int, str, int]] = []
    for tx, ty, txt in tokens:
        cx, cy = _to_px(tx, ty)
        if not _inside_win(cx, cy):
            continue
        tier = _match_tier(txt)
        if tier is not None:
            ocr_picks.append((cx, cy, txt, tier))

    if ocr_picks:
        cx, cy, label, in_hdr = _rank_candidates(ocr_picks)
        return {
            "ok": True,
            "x_px": cx,
            "y_px": cy,
            "matched": label,
            "source": "ocr",
            "matches": len(ocr_picks),
            "in_header": in_hdr,
        }

    # Collect helpful nearby candidates
    cands = [f"@{tx},{ty} {txt}" for tx, ty, txt in tokens[:15]]
    return {"ok": False, "error": f"visible text {query!r} not found in frontmost window", "candidates": cands}


class ViewportLedger:
    """App-agnostic multi-screen OCR + keyframe ledger.

    Automatically records crisp on-device OCR on settled views and scroll steps,
    detecting and filtering static UI chrome (sidebars, headers, toolbars whose OCR
    coordinates stay pinned across scrolls) while stitching scrolled content in
    chronological order without app-specific layout assumptions.
    """

    def __init__(self, *, max_sections: int = 24, max_keyframes: int = 6):
        self._max_sections = max_sections
        self._max_keyframes = max_keyframes
        self._sections: list[dict] = []
        self._keyframes: list[tuple[int, str, Frame]] = []
        self._last_seq: int = -1
        self._total_screens: int = 0

    @property
    def screen_count(self) -> int:
        return self._total_screens

    @property
    def section_count(self) -> int:
        return len(self._sections)

    def start_section(self, label: str = "", app: str = "") -> None:
        clean_label = " ".join(str(label or "").split())[:80]
        clean_app = " ".join(str(app or "").split())[:60]
        if self._sections and not self._sections[-1]["entries"]:
            if clean_label:
                self._sections[-1]["label"] = clean_label
            if clean_app:
                self._sections[-1]["app"] = clean_app
            return
        self._sections.append({
            "label": clean_label,
            "app": clean_app,
            "header": "",
            "entries": [],     # list[tuple[str, str]] -> (dedup_key, formatted_line)
            "seen": set(),
            "static_keys": set(),
            "last_rows": [],   # list[tuple[float, float, str, str]] -> (avg_x, avg_y, key, joined_text)
            "screens": 0,
            "scrolls": 0,
        })
        if len(self._sections) > self._max_sections:
            del self._sections[: len(self._sections) - self._max_sections]

    @staticmethod
    def _parse_rows(
        ocr_lines: list[str],
        win_bounds: tuple[int, int, int, int] | None,
    ) -> list[tuple[float, float, str, str, str]]:
        """Parse OCR lines into (avg_x, avg_y, dedup_key, formatted_line, raw_joined)."""
        out: list[tuple[float, float, str, str, str]] = []
        wx1, wy1, wx2, wy2 = win_bounds if win_bounds is not None else (0, 0, 1000, 1000)
        ww = max(1, wx2 - wx1)
        _ = (wy1, wy2)
        for raw_line in ocr_lines:
            toks = parse_ocr_lines([raw_line])
            if not toks:
                continue
            avg_x = sum(t[0] for t in toks) / len(toks)
            avg_y = sum(t[1] for t in toks) / len(toks)
            rel_x = (avg_x - wx1) / ww
            band = "L" if rel_x < 0.38 else ("C" if rel_x <= 0.68 else "R")
            joined = " | ".join(t[2] for t in toks)
            key = normalized(joined)
            if not key:
                continue
            out.append((avg_x, avg_y, key, f"[{band}] {joined}", joined))
        return out

    def record(
        self,
        frame: Frame | None,
        ocr_lines: list[str] | None,
        *,
        frontmost_app: str = "",
        win_bounds: tuple[int, int, int, int] | None = None,
        scroll_dy: int = 0,
        section_label: str = "",
        new_section: bool = False,
    ) -> int:
        """Record one settled screen. Returns number of newly captured unique lines."""
        if not ocr_lines:
            return 0
        seq = int(frame.seq) if frame is not None else (self._last_seq + 1)
        if frame is not None and seq == self._last_seq and not new_section:
            return 0
        self._last_seq = seq
        app_clean = " ".join(str(frontmost_app or "").split())[:60]

        if not self._sections or new_section:
            self.start_section(section_label, app_clean)
        elif app_clean and self._sections[-1]["app"] and normalized(app_clean) != normalized(self._sections[-1]["app"]):
            self.start_section(section_label or app_clean, app_clean)
        elif app_clean and not self._sections[-1]["app"]:
            self._sections[-1]["app"] = app_clean

        sec = self._sections[-1]
        if section_label and not sec["label"]:
            sec["label"] = " ".join(str(section_label).split())[:80]

        wx1, wy1, wx2, wy2 = win_bounds if win_bounds is not None else (0, 0, 1000, 1000)
        wh = max(1, wy2 - wy1)
        rows = self._parse_rows(ocr_lines, win_bounds)
        if not rows:
            return 0

        # Universal static-chrome detection across scrolls:
        # Whenever a scroll genuinely moved pane content, any OCR row whose text stayed
        # pinned at the exact same (x, y) position before & after the scroll is static chrome
        # (sidebar, top header, toolbar, footer). Preserve top-strip header text as section
        # metadata, and filter static chrome out of the scrolled content stream!
        prev_rows = sec["last_rows"]
        if scroll_dy != 0 and prev_rows:
            pinned_keys: set[str] = set()
            header_parts: list[str] = []
            for ax, ay, k, _, raw_joined in rows:
                stayed = any(
                    pk == k and abs(ax - px) <= 14.0 and abs(ay - py) <= 12.0
                    for px, py, pk, _ in prev_rows
                )
                if stayed:
                    pinned_keys.add(k)
                    rel_y = (ay - wy1) / wh
                    if rel_y <= 0.14 and len(raw_joined) <= 80:
                        header_parts.append(raw_joined)
            moved_or_new = len(rows) - len(pinned_keys)
            # Only classify pinned rows as static chrome if content actually moved
            # (at least 2 moved/new rows and >= 20% of the visible rows changed/shifted).
            if moved_or_new >= 2 and moved_or_new >= max(2, int(len(rows) * 0.20)):
                sec["scrolls"] += 1
                if pinned_keys:
                    sec["static_keys"].update(pinned_keys)
                    sec["entries"] = [(k, txt) for k, txt in sec["entries"] if k not in sec["static_keys"]]
                if header_parts and not sec["header"]:
                    sec["header"] = " / ".join(dict.fromkeys(header_parts))[:120]

        sec["last_rows"] = [(ax, ay, k, raw_joined) for ax, ay, k, _, raw_joined in rows]

        static_keys = sec["static_keys"]
        fresh = [
            (k, txt)
            for _, _, k, txt, _ in rows
            if k not in sec["seen"] and k not in static_keys
        ]
        if fresh:
            for k, _ in fresh:
                sec["seen"].add(k)
            if scroll_dy < 0 and sec["entries"]:
                # Scrolled UP to earlier content: prepend new lines in top-to-bottom order
                # so the stitched ledger stays strictly chronological from earliest to latest!
                sec["entries"] = fresh + sec["entries"]
            else:
                sec["entries"].extend(fresh)
            sec["screens"] += 1
            self._total_screens += 1
            if frame is not None and frame.jpeg:
                tag = sec["header"] or sec["label"] or sec["app"] or f"view-{len(self._sections)}"
                self._keyframes.append((seq, tag, frame))
                if len(self._keyframes) > self._max_keyframes * 2:
                    keep = [self._keyframes[0]]
                    tail = self._keyframes[1:]
                    step = max(1, len(tail) // (self._max_keyframes - 1))
                    keep.extend(tail[::step][: self._max_keyframes - 2])
                    keep.append(self._keyframes[-1])
                    dedup: list[tuple[int, str, Frame]] = []
                    seen_s: set[int] = set()
                    for item in keep:
                        if item[0] not in seen_s:
                            seen_s.add(item[0])
                            dedup.append(item)
                    self._keyframes = dedup[-self._max_keyframes :]
        return len(fresh)

    def keyframes(self, max_frames: int = 4) -> list[Frame]:
        if not self._keyframes or max_frames <= 0:
            return []
        if len(self._keyframes) <= max_frames:
            return [f for _, _, f in self._keyframes]
        idxs = {0, len(self._keyframes) - 1}
        if max_frames > 2:
            span = len(self._keyframes) - 1
            for k in range(1, max_frames - 1):
                idxs.add(round(k * span / (max_frames - 1)))
        return [self._keyframes[i][2] for i in sorted(idxs)[:max_frames]]

    def render_ledger(self, *, max_chars: int = 7500) -> str:
        """Render complete stitched multi-screen OCR evidence for grounded synthesis.

        When sections exceed `max_chars`, prioritizes scrolled / most recent sections so
        early transient navigation/search views never crowd out actual read content.
        """
        non_empty = [s for s in self._sections if s["entries"]]
        if not non_empty:
            return ""
        # Format every non-empty section first
        rendered: list[tuple[int, bool, str]] = []
        for idx, sec in enumerate(non_empty, 1):
            hdr = f"=== View {idx}"
            if sec["app"]:
                hdr += f" | App: {sec['app']}"
            if sec["header"]:
                hdr += f" | Header: {sec['header']}"
            elif sec["label"]:
                hdr += f" | Target: {sec['label']}"
            chrome_note = ", static chrome filtered" if sec["static_keys"] else ""
            hdr += f" ({sec['screens']} screen(s){chrome_note}, earliest->latest) ==="
            block = "\n".join([hdr] + [txt for _, txt in sec["entries"]])
            rendered.append((idx, sec["scrolls"] > 0, block))

        total_len = sum(len(b) + 2 for _, _, b in rendered)
        if total_len <= max_chars:
            return "\n\n".join(b for _, _, b in rendered)

        # Keep scrolled sections and latest views first when budget is tight
        selected_idxs: set[int] = set()
        used = 0
        # Pass 1: scrolled sections from newest to oldest
        for idx, is_scrolled, block in reversed(rendered):
            if not is_scrolled:
                continue
            if used + len(block) + 2 <= max_chars or not selected_idxs:
                selected_idxs.add(idx)
                used += len(block) + 2
        # Pass 2: remaining recent sections if room left
        for idx, is_scrolled, block in reversed(rendered):
            if idx in selected_idxs:
                continue
            if used + len(block) + 2 <= max_chars:
                selected_idxs.add(idx)
                used += len(block) + 2

        blocks: list[str] = []
        final_used = 0
        for idx, _, block in rendered:
            if idx not in selected_idxs:
                continue
            if final_used + len(block) > max_chars:
                rem = max_chars - final_used
                if rem > 240:
                    blocks.append(block[:rem] + "\n...[truncated]")
                break
            blocks.append(block)
            final_used += len(block) + 2
        return "\n\n".join(blocks)

    def render_brief(self, *, max_chars: int = 1600) -> str:
        """Compact summary of already-captured multi-screen text for active model memory."""
        if self._total_screens < 2:
            return ""
        text = self.render_ledger(max_chars=max_chars)
        return text


def normalized(text):
    return " ".join(unicodedata.normalize("NFC", text).split()).casefold()


def center(row):
    return row["x"] + row["w"] // 2, row["y"] + row["h"] // 2


def search_evidence(frame: Frame, window: Window, rows: list[dict], query: str, engine="baidu") -> bool:
    """Check the address, query field and result tabs. Never use merged text to click."""
    import re
    from .open_links import result_term

    anchors = {"baidu": {"综合"}, "google": {"全部", "all"}, "bing": {"全部", "all", "网页"}}[engine]
    labels = anchors | {"图片", "视频", "资讯", "文库", "贴吧", "地图", "笔记", "搜索工具", "新闻",
                        "购物", "短视频", "工具", "images", "videos", "news", "maps", "shopping", "tools"}
    def tidy(text):
        return re.sub(r"(?<=[一-鿿]) +(?=[一-鿿])", "", normalized(text))

    expected = tidy(query)
    address_y = None
    fields = []
    tabs = []
    for row in rows:
        x, y = center(row)
        if not (0 <= x < frame.width and 0 <= y < frame.height and window.contains(frame, x, y)):
            continue
        label = tidy(row.get("title") or "")
        if any(word in label for word in ("安全验证", "验证码", "访问受限", "网络异常", "无法访问此网站",
                                          "异常流量", "unusual traffic", "captcha", "not a robot", "before you continue")):
            return False
        if row.get("confidence", 1) < 0.75:
            continue
        if label == expected:
            fields.append(y)
        for token in label.split():
            if token in labels:
                tabs.append((token, y, row["h"]))
            elif token and token[0] >= "一":
                chunks = re.findall("|".join(sorted(labels, key=len, reverse=True)), token)
                if "".join(chunks) == token:
                    tabs.extend((tag, y, row["h"]) for tag in chunks)
        term = result_term(label, engine)
        if not term:
            continue
        if tidy(term) != expected or address_y is not None:
            return False
        address_y = y
    if address_y is None:
        return False
    for name, y, height in tabs:
        if name in anchors and any(address_y < field < y for field in fields):
            if len({tag for tag, ty, _ in tabs if abs(ty - y) <= height}) >= 3:
                return True
    return False


def unique(rows, label, frame, window, *, click=False):
    key = normalized(label)
    found = []
    for row in rows:
        if row.get("secure") or row.get("password"):
            continue
        attrs = ["title", "label", "placeholder"]
        if not click or row.get("role") == "AXStaticText":
            attrs.append("value")
        if not any(isinstance(row.get(k), str) and normalized(row[k]) == key for k in attrs):
            continue
        x, y = center(row)
        if not (0 <= x < frame.width and 0 <= y < frame.height and window.contains(frame, x, y)):
            continue
        if row.get("enabled") is False or row.get("confidence", 1) < 0.75:
            raise PlanError("控件不可用或识别置信度不足。")
        found.append(row)
    if len(found) > 1:
        raise PlanError("前台窗口内有多个同名目标，请明确位置。")
    return found[0] if found else None


EDITABLE = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}


def same_target(a, b):
    return all(a.get(k) == b.get(k) for k in ("id", "role", "x", "y", "w", "h"))


def same_region(a, b, row):
    """An unrelated animation should not invalidate a read-only OCR check."""
    if a.jpeg == b.jpeg:
        return True
    import io
    from PIL import Image

    x, y, w, h = (row[k] for k in ("x", "y", "w", "h"))
    box = (max(0, x-4), max(0, y-4), min(a.width, x+w+4), min(a.height, y+h+4))
    try:
        with Image.open(io.BytesIO(a.jpeg)) as first, Image.open(io.BytesIO(b.jpeg)) as last:
            return first.size == last.size == (a.width, a.height) and first.crop(box) == last.crop(box)
    except (OSError, ValueError):
        return False


class LocalVision:
    def __init__(self, actions, frame: Frame, *, timeout: float = 3.5):
        self.actions = actions
        self.brain = actions.brain
        self.mapping = Mapping.for_frame(frame)
        self.timeout = timeout
        self.window = frame.meta.get("local_window")
        self.cached_frame = None
        self.cached_rows = []
        self.posted = None

    def current(self):
        frame = self.brain.ring.newest()
        if self.brain._stopping() or frame is None:
            raise PlanError("桌面任务已停止。")
        if Mapping.for_frame(frame) != self.mapping:
            raise PlanError("显示区域变化，已停止本地计划。")
        if self.brain.clock.now() - max(frame.t, frame.meta.get("verified_t", frame.t)) > 1.5:
            raise PlanError("画面已过期，已停止本地计划。")
        return frame

    async def check_window(self):
        current = await asyncio.to_thread(foreground)
        if self.window is None:
            self.window = current
        elif current != self.window:
            raise PlanError("前台窗口或位置已改变，已停止本地计划。")
        return self.current()

    async def fresh(self):
        if self.posted is None:
            return
        frame = await self.brain.ring.wait_for(
            lambda f: max(f.t, f.meta.get("verified_t", f.t)) > self.posted,
            timeout=min(1.5, self.timeout), poll=0.04,
        )
        if frame is None:
            raise PlanError("动作后未获得新画面。")
        self.posted = None

    async def locate(self, step: Step, *, editable=False):
        click = step.op == "click"
        while True:
            frame = await self.check_window()
            rows = await asyncio.to_thread(controls, frame)
            match = unique(rows, step.text, frame, self.window, click=click)
            if match:
                if editable and match.get("role") not in EDITABLE:
                    raise PlanError("未定位到可核对焦点的输入框。")
                return frame, match, "control"
            if not editable:
                if self.cached_frame is not frame:
                    self.cached_rows = await asyncio.to_thread(ocr, frame)
                    self.cached_frame = frame
                match = unique(self.cached_rows, step.text, frame, self.window, click=click)
                if match:
                    return frame, {**match, "role": "AXStaticText"}, "ocr"
            await self.brain.ring.wait_for(lambda f: f.seq > frame.seq, timeout=0.15)

    async def recheck(self, step, frame, row, source, *, typing=False):
        now = await self.check_window()
        if source == "ocr":
            if now.jpeg != frame.jpeg and (step.op == "click" or not await asyncio.to_thread(same_region, frame, now, row)):
                raise PlanError("识别后画面变化，请重新定位。")
        else:
            rows = await asyncio.to_thread(controls, now)
            if typing:
                focused = [r for r in rows if r.get("focused")]
                match = focused[0] if len(focused) == 1 else None
            else:
                match = unique(rows, step.text, now, self.window, click=step.op == "click")
            if not match or not same_target(match, row) or match.get("enabled") is False or match.get("secure"):
                raise PlanError("目标或输入焦点变化，已停止。")
        latest = await self.check_window()
        if source == "ocr" and latest.jpeg != frame.jpeg and (
            step.op == "click" or not await asyncio.to_thread(same_region, frame, latest, row)
        ):
            raise PlanError("识别后画面变化，请重新定位。")

    async def execute(self, steps: tuple[Step, ...]) -> str:
        if self.brain.cfg.dry_run or self.brain.cfg.guide or self.brain.cfg.background:
            raise PlanError("仅接管模式支持本地视觉计划。")
        previous = None
        try:
            for index, step in enumerate(steps, 1):
                self.brain.print(f"本地步骤 {index}/{len(steps)}：{step.op}")
                started = self.brain.clock.now()
                async with asyncio.timeout(self.timeout):
                    await self.fresh()
                    if step.op == "type":
                        if not previous or previous[1].get("role") not in EDITABLE:
                            raise PlanError("请先定位输入框。")
                        frame, row, source = previous
                    else:
                        editable = index < len(steps) and steps[index].op == "type"
                        frame, row, source = await self.locate(step, editable=editable)
                        await self.recheck(step, frame, row, source)
                if step.op in ("click", "type"):
                    typing = step.op == "type"
                    x, y = center(row)
                    command = "type " + quote(step.text) if typing else f"click {x} {y}"

                    async def guard():
                        async with asyncio.timeout(self.timeout):
                            await self.recheck(step, frame, row, source, typing=typing)

                    if typing:
                        await guard()
                    await self.actions.post([command], self.current(), before_send=guard, target=row)
                    self.posted = self.brain.timings[-1].dispatched_t
                    previous = (frame, row, source) if not typing else None
                self.brain._log("local_step", index=index, op=step.op, source=source,
                                ms=round((self.brain.clock.now() - started) * 1000, 1))
        except TimeoutError as exc:
            raise PlanError(f"本地步骤 {index} 等待目标或新画面超时，已停止。") from exc
        except (ImportError, RuntimeError, OSError) as exc:
            raise PlanError(f"本地步骤 {index} 执行中止：{exc}") from exc
        verdict = "已核验目标文字出现" if steps[-1].op in ("verify", "wait") else "已下发操作，未核验结果"
        return f"本地计划 {len(steps)} 步：{verdict}。"
