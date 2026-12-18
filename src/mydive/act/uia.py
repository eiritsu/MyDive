"""Read the foreground window through UI Automation, in AX table coordinates."""

from __future__ import annotations

import time
from collections import deque

from .._win32 import ensure_dpi_aware


_ROLES = {
    "ButtonControl": "AXButton",
    "CheckBoxControl": "AXCheckBox",
    "ComboBoxControl": "AXComboBox",
    "DataItemControl": "AXCell",
    "DocumentControl": "AXTextArea",
    "EditControl": "AXTextField",
    "HyperlinkControl": "AXLink",
    "ListItemControl": "AXRow",
    "MenuItemControl": "AXMenuItem",
    "RadioButtonControl": "AXRadioButton",
    "SliderControl": "AXSlider",
    "SpinnerControl": "AXIncrementor",
    "SplitButtonControl": "AXMenuButton",
    "TabItemControl": "AXTab",
    "TextControl": "AXStaticText",
    "TreeItemControl": "AXRow",
}


def _bounds(rect, display, width: int, height: int) -> tuple[int, int, int, int] | None:
    # Both UIA and displays_win use physical pixels. Subtract the virtual
    # origin before scaling to the capture, with no second DPI correction.
    left, top = rect.left - display.x, rect.top - display.y
    right, bottom = rect.right - display.x, rect.bottom - display.y
    if right - left < 4 or bottom - top < 4:
        return None
    if not (0 <= (left + right) / 2 < display.width_pt and 0 <= (top + bottom) / 2 < display.height_pt):
        return None
    sx, sy = width / display.width_pt, height / display.height_pt
    x, y = max(0, round(left * sx)), max(0, round(top * sy))
    w, h = min(width, round(right * sx)) - x, min(height, round(bottom * sy)) - y
    return (x, y, w, h) if w > 0 and h > 0 else None


def _visible_controls(root, deadline: float):
    """Breadth first, without materializing potentially huge child lists."""
    pending = deque([(root, 0)])
    visited = 0
    while pending:
        control, depth = pending.popleft()
        while control is not None:
            if visited >= 500 or time.perf_counter() >= deadline:
                return
            visited += 1
            try:
                # Fail closed: do not read any text, even from descendants,
                # when a provider marks a password or this check fails.
                password = control.IsPassword
                if password is not None and not password and not control.IsOffscreen:
                    yield control
                    if depth < 10 and time.perf_counter() < deadline:
                        child = control.GetFirstChildControl()
                        if child is not None:
                            pending.append((child, depth + 1))
            except Exception:
                pass  # Providers can disappear while walking the tree.
            if depth == 0 or time.perf_counter() >= deadline:
                break  # Never follow siblings of the foreground window.
            try:
                control = control.GetNextSiblingControl()
            except Exception:
                break


def _describe(control, display, width: int, height: int) -> dict | None:
    role = _ROLES.get(control.ControlTypeName)
    if not role:
        return None
    box = _bounds(control.BoundingRectangle, display, width, height)
    if box is None:
        return None
    title = (control.Name or "").strip()[:120]
    if role == "AXStaticText" and not title:
        return None
    x, y, w, h = box
    item = {
        "role": role, "x": x, "y": y, "w": w, "h": h,
        "enabled": bool(control.IsEnabled), "focused": bool(control.HasKeyboardFocus),
    }
    if title:
        item["title"] = title
    if ident := (control.AutomationId or "").strip():
        item["id"] = ident[:80]
    if role in {"AXTextField", "AXComboBox"}:
        try:
            value = control.GetValuePattern().Value
            if isinstance(value, str) and value.strip():
                item["value"] = value.strip()[:120]
        except Exception:
            pass  # ValuePattern is optional, even on some edits.
    return item


def scan_front_elements(display, width: int, height: int, *, limit: int = 120, budget_s: float = 0.2) -> list[dict]:
    """Scan one foreground window. The budget is checked between native calls."""
    if width <= 0 or height <= 0 or limit <= 0 or budget_s <= 0:
        return []
    try:
        ensure_dpi_aware()
        import uiautomation as auto
        import win32gui

        with auto.UIAutomationInitializerInThread():
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                return []
            root = auto.ControlFromHandle(hwnd)
            deadline = time.perf_counter() + budget_s
            results = []
            for control in _visible_controls(root, deadline):
                try:
                    item = _describe(control, display, width, height)
                except Exception:
                    continue  # Stale UIA element.
                if item is not None:
                    item["n"] = len(results) + 1
                    results.append(item)
                    if len(results) >= limit:
                        break
            return results if win32gui.GetForegroundWindow() == hwnd else []
    except ImportError as exc:
        raise RuntimeError("Windows UI Automation requires uiautomation and pywin32") from exc
    except Exception as exc:
        raise RuntimeError("Windows UI Automation is unavailable") from exc
