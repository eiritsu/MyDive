"""Native macOS AXObserver UI-invalidation monitor (cross-platform safe).

Mirrors Skydive's `UIElementTreeInvalidationMonitor`: attaches a lightweight
`AXObserver` to the frontmost application's PID and wakes capture/FrameFence
the instant a window, focus, value, selection, or layout notification fires.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Callable

_AX_NOTIFICATIONS = (
    "AXFocusedWindowChanged",
    "AXFocusedUIElementChanged",
    "AXValueChanged",
    "AXSelectedChildrenChanged",
    "AXLayoutChanged",
    "AXTitleChanged",
    "AXCreated",
    "AXUIElementDestroyed",
)


class AXInvalidationMonitor:
    """Watches frontmost app Accessibility notifications to wake capture immediately."""

    def __init__(
        self,
        on_change: Callable[[], None] | None = None,
        *,
        min_callback_interval_s: float = 0.04,
    ) -> None:
        self._on_change = on_change
        self._min_interval_s = max(0.01, float(min_callback_interval_s))
        self.last_change_mono: float = 0.0
        self.change_count: int = 0
        self.current_pid: int | None = None
        self._last_cb_mono: float = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._win_thread_id: int | None = None
        self._lock = threading.Lock()

    def record_change(self, *, now: float | None = None) -> None:
        """Record an invalidation event (also exposed for deterministic tests)."""
        ts = time.monotonic() if now is None else float(now)
        fire = False
        with self._lock:
            self.last_change_mono = ts
            self.change_count += 1
            if self._on_change is not None and (ts - self._last_cb_mono) >= self._min_interval_s:
                self._last_cb_mono = ts
                fire = True
        if fire and self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                pass

    def changed_since(self, mono_t: float) -> bool:
        with self._lock:
            return self.last_change_mono > float(mono_t)

    def quiet_for(self, now: float | None = None) -> float:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if self.last_change_mono <= 0.0:
                return float("inf")
            return max(0.0, ts - self.last_change_mono)

    def start(self) -> "AXInvalidationMonitor":
        if sys.platform == "darwin":
            target = self._run_macos
        elif sys.platform == "win32":
            target = self._run_windows
        else:
            return self
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=target, name="mydive-ax-observer", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if sys.platform == "win32" and self._win_thread_id:
            try:
                import ctypes

                ctypes.WinDLL("user32", use_last_error=True).PostThreadMessageW(
                    int(self._win_thread_id), 0x0012, 0, 0
                )
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _run_windows(self) -> None:
        """Native Windows SetWinEventHook UI-invalidation monitor."""
        try:
            import ctypes
            from ctypes import wintypes
        except Exception:
            return

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        WINEVENTPROC = ctypes.WINFUNCTYPE(
            None,
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.HWND,
            wintypes.LONG,
            wintypes.LONG,
            wintypes.DWORD,
            wintypes.DWORD,
        )
        user32.SetWinEventHook.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HMODULE,
            WINEVENTPROC,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        user32.SetWinEventHook.restype = wintypes.HANDLE
        user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        user32.UnhookWinEvent.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        msg = wintypes.MSG()
        # Create message queue before stop() can post WM_QUIT.
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._win_thread_id = int(kernel32.GetCurrentThreadId())

        def _on_event(_hook, _event, _hwnd, _id_obj, _id_child, _event_thread, _time_ms) -> None:
            self.record_change()

        cb = WINEVENTPROC(_on_event)
        # WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS = 0x0002
        flags = 0x0002
        ranges = (
            (0x0003, 0x0003),  # EVENT_SYSTEM_FOREGROUND
            (0x8002, 0x8003),  # EVENT_OBJECT_SHOW / HIDE
            (0x8005, 0x8006),  # EVENT_OBJECT_FOCUS / SELECTION
            (0x800C, 0x800C),  # EVENT_OBJECT_NAMECHANGE
            (0x800E, 0x800E),  # EVENT_OBJECT_VALUECHANGE
        )
        hooks = []
        try:
            for lo, hi in ranges:
                h = user32.SetWinEventHook(lo, hi, None, cb, 0, 0, flags)
                if h:
                    hooks.append(h)
            if not hooks:
                return
            while not self._stop.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
        finally:
            for h in hooks:
                try:
                    user32.UnhookWinEvent(h)
                except Exception:
                    pass
            self._win_thread_id = None

    def _run_macos(self) -> None:
        try:
            import ApplicationServices as AS
            import CoreFoundation as CF
            from AppKit import NSWorkspace
            import objc
        except Exception:
            return

        observer = None
        app_el = None
        rl = CF.CFRunLoopGetCurrent()
        rl_source = None

        def _callback(_obs, _el, _notif, _refcon) -> None:
            self.record_change()

        def _detach() -> None:
            nonlocal observer, app_el, rl_source
            if observer is not None and app_el is not None:
                for name in _AX_NOTIFICATIONS:
                    try:
                        AS.AXObserverRemoveNotification(observer, app_el, name)
                    except Exception:
                        pass
            if rl_source is not None:
                try:
                    CF.CFRunLoopRemoveSource(rl, rl_source, CF.kCFRunLoopDefaultMode)
                except Exception:
                    pass
                rl_source = None
            observer = None
            app_el = None
            self.current_pid = None

        def _attach(pid: int) -> None:
            nonlocal observer, app_el, rl_source
            _detach()
            if not pid:
                return
            try:
                err, obs = AS.AXObserverCreate(pid, _callback, None)
                if err != 0 or obs is None:
                    return
                el = AS.AXUIElementCreateApplication(pid)
                added = 0
                for name in _AX_NOTIFICATIONS:
                    try:
                        if AS.AXObserverAddNotification(obs, el, name, None) == 0:
                            added += 1
                    except Exception:
                        pass
                if added == 0:
                    return
                src = AS.AXObserverGetRunLoopSource(obs)
                CF.CFRunLoopAddSource(rl, src, CF.kCFRunLoopDefaultMode)
                observer = obs
                app_el = el
                rl_source = src
                self.current_pid = pid
            except Exception:
                _detach()

        try:
            while not self._stop.is_set():
                with objc.autorelease_pool():
                    try:
                        front = NSWorkspace.sharedWorkspace().frontmostApplication()
                        pid = int(front.processIdentifier()) if front is not None else 0
                        if pid and pid != self.current_pid:
                            _attach(pid)
                    except Exception:
                        pass
                    CF.CFRunLoopRunInMode(CF.kCFRunLoopDefaultMode, 0.25, False)
        finally:
            _detach()
