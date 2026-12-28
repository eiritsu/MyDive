"""Executor: runs validated commands as OS input (live) or prints them (dry-run)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Callable

from ..clock import SessionClock
from ..commands import ELEMENT_VERBS, Command
from ..safety.killswitch import KillSwitch
from ..types import Frame
from .events import HeldState, OSEvent, plan_events, release_all
from .mapping import Mapping
from .yield_gate import USER_YIELDED_REOBSERVE, UserYieldGate

INPUT_VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait"}


def _norm_app_key(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


def list_installed_macos_apps() -> list[tuple[str, str]]:
    """Return [(app_display_name, full_path)] from standard macOS app directories."""
    if sys.platform != "darwin":
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for base in ("/Applications", "/System/Applications", os.path.expanduser("~/Applications")):
        try:
            entries = sorted(os.listdir(base))
        except OSError:
            continue
        for entry in entries:
            if not entry.endswith(".app"):
                continue
            stem = entry[:-4]
            key = _norm_app_key(stem)
            if key and key not in seen:
                seen.add(key)
                out.append((stem, os.path.join(base, entry)))
    return out


def _find_macos_app(name: str) -> str | None:
    key = _norm_app_key(name)
    if not key:
        return None
    apps = list_installed_macos_apps()
    for stem, full in apps:
        if _norm_app_key(stem) == key:
            return full
    for stem, full in apps:
        sk = _norm_app_key(stem)
        if len(key) >= 4 and (key in sk or sk in key):
            return full
    return None


_APP_TEXT_ALIASES: dict[str, tuple[str, ...]] = {
    "wechat": ("微信", "wechat"),
    "lark": ("飞书", "feishu", "lark"),
    "feishu": ("飞书", "feishu", "lark"),
    "dingtalk": ("钉钉", "dingtalk"),
    "googlechrome": ("chrome", "谷歌浏览器"),
    "microsoftedge": ("edge", "微软浏览器"),
    "safari": ("safari",),
    "finder": ("访达", "finder"),
    "notes": ("备忘录", "notes"),
    "mail": ("邮件", "mail"),
    "terminal": ("终端", "terminal"),
    "slack": ("slack",),
    "notion": ("notion",),
}


def match_installed_apps_for_text(text: str) -> list[str]:
    """Return installed app names whose normalized name or localized alias appears in `text`."""
    if sys.platform == "win32":
        from .win_apps import match_installed_apps_for_text as _win_match

        return _win_match(text)
    norm_text = _norm_app_key(text)
    raw_low = str(text or "").lower()
    if not norm_text:
        return []
    hits: list[str] = []
    for stem, _ in list_installed_macos_apps():
        sk = _norm_app_key(stem)
        matched = len(sk) >= 3 and sk in norm_text
        if not matched and sk in _APP_TEXT_ALIASES:
            matched = any(alias in raw_low or alias in norm_text for alias in _APP_TEXT_ALIASES[sk])
        if matched:
            hits.append(stem)
    return hits[:6]


BROWSER_IDS = {
    "Firefox": "org.mozilla.firefox", "Google Chrome": "com.google.Chrome",
    "Microsoft Edge": "com.microsoft.edgemac", "Safari": "com.apple.Safari",
}


def _running_macos_pid(app_name: str, app_path: str | None = None) -> int | None:
    """Resolve running macOS app PID without activating it."""
    if sys.platform != "darwin":
        return None
    try:
        from AppKit import NSDate, NSRunLoop, NSWorkspace

        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.0))
        apps = NSWorkspace.sharedWorkspace().runningApplications() or []
    except Exception:
        return None
    target_key = _norm_app_key(app_name)
    norm_path = os.path.realpath(app_path).rstrip("/") if app_path else ""
    stem_key = _norm_app_key(os.path.basename(app_path)[:-4]) if app_path and app_path.endswith(".app") else ""
    fallback: int | None = None
    for app in apps:
        try:
            pid = int(app.processIdentifier())
            if pid <= 0:
                continue
            burl = app.bundleURL()
            bpath = os.path.realpath(str(burl.path())).rstrip("/") if burl else ""
            if norm_path and bpath == norm_path:
                return pid
            lname = _norm_app_key(str(app.localizedName() or ""))
            bstem = _norm_app_key(os.path.basename(bpath)[:-4]) if bpath.endswith(".app") else ""
            if target_key and (lname == target_key or bstem == target_key):
                return pid
            if stem_key and (lname == stem_key or bstem == stem_key):
                return pid
            if fallback is None and len(target_key) >= 4 and (
                (lname and (target_key in lname or lname in target_key))
                or (bstem and (target_key in bstem or bstem in target_key))
            ):
                fallback = pid
        except Exception:
            continue
    return fallback


def _ax_bg_element_act(verb: str, gx: float, gy: float, text: str = "") -> bool:
    """Try macOS Accessibility API first in background mode (no focus steal)."""
    if sys.platform != "darwin":
        return False
    try:
        import ApplicationServices as AS
        from .ax import element_chain, press as ax_press

        chain = element_chain(gx, gy, depth=2)
    except Exception:
        return False
    if not chain:
        return False
    if verb == "el_press":
        return any(ax_press(el) for el in chain)
    if verb == "el_focus":
        for el in chain:
            try:
                if AS.AXUIElementSetAttributeValue(el.ref, "AXFocused", True) == 0:
                    return True
            except Exception:
                continue
        return False
    if verb == "el_type":
        for el in chain:
            try:
                AS.AXUIElementSetAttributeValue(el.ref, "AXFocused", True)
                if AS.AXUIElementSetAttributeValue(el.ref, "AXValue", text) == 0:
                    return True
            except Exception:
                continue
    return False


def open_browser_url(browser: str, url: str, *, background: bool = False) -> None:
    """One OS request, no keystrokes and no fallback to a different browser."""
    from ..open_links import link_error

    if browser not in BROWSER_IDS or not url.startswith("https://") or link_error(url):
        raise ValueError("浏览器或网址无效。")
    if sys.platform == "darwin":
        cmd = ["/usr/bin/open", *(["-g"] if background else []), "-b", BROWSER_IDS[browser], url]
        subprocess.run(cmd, check=True, timeout=5, capture_output=True)
    elif sys.platform == "win32" and browser != "Safari":
        from .win_apps import resolve_app

        exe = resolve_app(browser)
        if background:
            import ctypes

            ctypes.windll.shell32.ShellExecuteW(None, "open", exe, url, None, 4)
        else:
            subprocess.Popen([exe, url])
    else:
        raise ValueError("当前系统不支持所选浏览器。")


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None  # session time the last OS event was posted
    # A remote client's own clock when it posted the input (its ack's `at`),
    # comparable with frames' `captured`; None for local input.
    posted_client_t: float | None = None
    injected: bool = False
    error: str | None = None
    opened_app: str | None = None


def _win_hwnd_proc_stem(hwnd: int) -> tuple[int, str]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return 0, ""
    hproc = k32.OpenProcess(0x1000, False, pid.value)
    if not hproc:
        return int(pid.value), ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return int(pid.value), os.path.splitext(os.path.basename(buf.value))[0].strip().lower()
    finally:
        k32.CloseHandle(hproc)
    return int(pid.value), ""


def _win_expected_stems(target: str, resolved: str) -> set[str]:
    stems: set[str] = set()
    for raw in (resolved, target):
        s = str(raw or "").strip()
        if not s:
            continue
        base = os.path.splitext(os.path.basename(s))[0].strip().lower()
        norm = "".join(ch for ch in base if ch.isalnum())
        if norm:
            stems.add(norm)
    alias_map = {
        "microsoftedge": {"msedge", "edge"},
        "edge": {"msedge"},
        "googlechrome": {"chrome"},
        "chrome": {"chrome"},
        "wechat": {"weixin", "wechat"},
        "weixin": {"weixin", "wechat"},
        "微信": {"weixin", "wechat"},
        "feishu": {"feishu", "lark"},
        "lark": {"feishu", "lark"},
        "飞书": {"feishu", "lark"},
        "dingtalk": {"dingtalk"},
        "钉钉": {"dingtalk"},
        "notepad": {"notepad"},
        "记事本": {"notepad"},
        "code": {"code"},
        "vscode": {"code"},
        "visualstudiocode": {"code"},
    }
    for key in list(stems):
        if key in alias_map:
            stems.update(alias_map[key])
    low_t = "".join(ch for ch in str(target or "").lower() if ch.isalnum())
    if low_t in alias_map:
        stems.update(alias_map[low_t])
    return stems


def _activate_windows_app(target: str, resolved: str, timeout_s: float = 2.0) -> bool:
    """Bring the opened Windows app window to foreground reliably (bypasses background Foreground Lock)."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    expected = _win_expected_stems(target, resolved)
    if not expected:
        return False
    user32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    SW_RESTORE = 9
    GW_OWNER = 4

    def _matches(stem: str) -> bool:
        norm = "".join(ch for ch in stem.lower() if ch.isalnum())
        return bool(norm) and (norm in expected or any(e in norm or norm in e for e in expected if len(e) >= 4))

    def _find_target_hwnd() -> int:
        found: list[tuple[int, int]] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd):
                return True
            if user32.GetWindow(hwnd, GW_OWNER):
                return True
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if not user32.IsIconic(hwnd) and (w < 120 or h < 80):
                return True
            _, stem = _win_hwnd_proc_stem(hwnd)
            if _matches(stem):
                found.append((w * h, int(hwnd)))
            return True

        user32.EnumWindows(_cb, 0)
        if not found:
            return 0
        found.sort(key=lambda item: item[0], reverse=True)
        return found[0][1]

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        fg = user32.GetForegroundWindow()
        if fg:
            _, fg_stem = _win_hwnd_proc_stem(int(fg))
            if _matches(fg_stem):
                return True
        hwnd = _find_target_hwnd()
        if hwnd:
            try:
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                fg_hwnd = user32.GetForegroundWindow()
                cur_tid = k32.GetCurrentThreadId()
                fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
                attached_fg = bool(fg_tid and fg_tid != cur_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
                attached_tgt = bool(tgt_tid and tgt_tid != cur_tid and user32.AttachThreadInput(cur_tid, tgt_tid, True))
                try:
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                finally:
                    if attached_tgt:
                        user32.AttachThreadInput(cur_tid, tgt_tid, False)
                    if attached_fg:
                        user32.AttachThreadInput(cur_tid, fg_tid, False)
                if user32.GetForegroundWindow() != hwnd:
                    # Fallback: brief Alt key pulse unlocks Windows Foreground Lock for SetForegroundWindow
                    from .._win32 import OUR_TAG

                    user32.keybd_event(0x12, 0, 0, OUR_TAG)
                    user32.keybd_event(0x12, 0, 2, OUR_TAG)
                    user32.SetForegroundWindow(hwnd)
                    user32.BringWindowToTop(hwnd)
            except Exception:
                pass
            fg2 = user32.GetForegroundWindow()
            if fg2:
                _, fg2_stem = _win_hwnd_proc_stem(int(fg2))
                if _matches(fg2_stem):
                    return True
        time.sleep(0.08)
    return False


class Executor:
    def __init__(
        self,
        backend,
        clock: SessionClock,
        killswitch: KillSwitch | None = None,
        live: bool = False,
        *,
        background: bool = False,
        virtual_cursor: bool = False,
        pointer_speed: str = "normal",
        pointer_callback: Callable[[float, float, str, str], None] | None = None,
        yield_gate: UserYieldGate | None = None,
    ):
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self.background = background
        self.virtual_cursor = virtual_cursor
        self.pointer_speed = pointer_speed
        self.pointer_callback = pointer_callback
        self.yield_gate = yield_gate
        self.user_event_count: Callable[[], int] | None = None
        self.held = HeldState()
        # Where the last posted pointer event went, and where the held mouse
        # button went down: release_all lets go there.
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None

    def _emit_pointer(self, x: float, y: float, action: str, label: str = "") -> None:
        cb = self.pointer_callback
        if cb is None:
            return
        try:
            cb(float(x), float(y), action, label)
        except Exception:
            pass

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        if cmd.verb in ELEMENT_VERBS:
            el = cmd.args.get("element")
            if not isinstance(el, dict) or frame is None:
                res.error = "element target unavailable"
                return res
            cx = int(el["x"] + el["w"] // 2)
            cy = int(el["y"] + el["h"] // 2)
            mapping = Mapping.for_frame(frame)
            if self.live and self.background and sys.platform == "darwin":
                gx, gy = mapping.to_global(cx, cy)
                self._emit_pointer(gx, gy, "click", "点击" if cmd.verb == "el_press" else "输入")
                if _ax_bg_element_act(cmd.verb, gx, gy, str(cmd.args.get("text", ""))):
                    res.posted_t = self.clock.now()
                    res.injected = True
                    return res
            evs = plan_events(Command("click", {"x": cx, "y": cy, "button": "left", "count": 1}, cmd.raw), mapping, deepcopy(self.held))
            if cmd.verb == "el_type":
                evs.append(OSEvent("sleep", ms=60))
                evs.extend(plan_events(Command("type", {"text": cmd.args.get("text", "")}, cmd.raw), mapping, deepcopy(self.held)))
            res.events = evs
            try:
                await self._post_events(res)
            except BaseException:
                self.release_all()
                raise
            if res.error:
                self.release_all()
            res.posted_t = self.clock.now()
            res.injected = self.live and res.error is None
            return res
        if cmd.verb == "open" and self.live:
            target = str(cmd.args.get("text") or cmd.args.get("name") or cmd.args.get("target") or "").strip()
            if not target:
                res.error = "open requires an app name or URL"
                return res
            aliases = {
                "微信": "WeChat",
                "访达": "Finder",
                "浏览器": "Safari",
                "终端": "Terminal",
                "备忘录": "Notes",
                "日历": "Calendar",
                "邮件": "Mail",
                "钉钉": "DingTalk",
                "飞书": "Lark",
                "系统设置": "System Settings",
            }
            app_name = aliases.get(target, target)
            try:
                if browser := cmd.args.get("browser"):
                    try:
                        open_browser_url(browser, target, background=self.background)
                    except (OSError, subprocess.SubprocessError, ValueError):
                        res.error = "browser launch failed"
                        return res
                    app_name = browser
                    if self.background and sys.platform == "darwin" and hasattr(self.backend, "target_pid"):
                        for _ in range(8):
                            pid = _running_macos_pid(browser)
                            if pid:
                                self.backend.target_pid = pid
                                break
                            await asyncio.sleep(0.05)
                elif sys.platform == "darwin":
                    bg_flags = ["-g"] if self.background else []
                    if target.startswith(("http://", "https://", "mailto:")) or os.path.exists(os.path.expanduser(target)):
                        subprocess.Popen(["/usr/bin/open", *bg_flags, os.path.expanduser(target)])
                    else:
                        app_path = _find_macos_app(app_name) or _find_macos_app(target)
                        open_cmd = ["/usr/bin/open", *bg_flags, app_path] if app_path else ["/usr/bin/open", *bg_flags, "-a", app_name]
                        r = subprocess.run(open_cmd, capture_output=True, text=True, timeout=5)
                        if r.returncode != 0 and ("-600" in (r.stderr or "") or "procNotFound" in (r.stderr or "")):
                            await asyncio.sleep(0.35)
                            r = subprocess.run(open_cmd, capture_output=True, text=True, timeout=5)
                        if r.returncode != 0 and app_path:
                            r = subprocess.run(["/usr/bin/open", *bg_flags, "-a", app_name], capture_output=True, text=True, timeout=5)
                        if r.returncode != 0 and app_name != target:
                            r = subprocess.run(["/usr/bin/open", *bg_flags, "-a", target], capture_output=True, text=True, timeout=5)
                        if r.returncode != 0:
                            res.error = (r.stderr or f"could not open {target}").strip()[:160]
                            return res
                        if self.background and hasattr(self.backend, "target_pid"):
                            for _ in range(8):
                                pid = _running_macos_pid(app_name, app_path)
                                if pid:
                                    self.backend.target_pid = pid
                                    break
                                await asyncio.sleep(0.05)
                        elif not self.background:
                            # macOS 15+ cooperative activation: `/usr/bin/open` from a background daemon
                            # may leave an already-running app behind another foreground window (e.g. DSH).
                            # Explicitly raise all windows via NSRunningApplication.activateWithOptions_(3).
                            for _ in range(6):
                                pid = _running_macos_pid(app_name, app_path) or _running_macos_pid(target, app_path)
                                if pid:
                                    try:
                                        from AppKit import NSRunningApplication

                                        ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                                        if ra is not None:
                                            ra.activateWithOptions_(3)
                                    except Exception:
                                        pass
                                    break
                                await asyncio.sleep(0.05)
                elif sys.platform == "win32":
                    from .win_apps import resolve_app

                    app_name = resolve_app(target)
                    if self.background:
                        import ctypes

                        # SW_SHOWNOACTIVATE = 4: open without stealing foreground focus
                        ctypes.windll.shell32.ShellExecuteW(None, "open", app_name, None, None, 4)
                        if hasattr(self.backend, "target_hwnd"):
                            self.backend.target_hwnd = None
                    else:
                        is_url_or_path = target.startswith(("http://", "https://", "mailto:")) or os.path.exists(
                            os.path.expanduser(target)
                        )
                        if is_url_or_path or not await asyncio.to_thread(_activate_windows_app, target, app_name, 0.25):
                            os.startfile(app_name)  # type: ignore[attr-defined]
                            if not is_url_or_path:
                                await asyncio.to_thread(_activate_windows_app, target, app_name, 2.0)
                res.opened_app = app_name
                res.posted_t = self.clock.now()
                res.injected = True
                if self.live:
                    await asyncio.sleep(0.15)
            except Exception as exc:
                res.error = str(exc)
            return res
        if cmd.verb == "copy" and self.live:
            res.error = "copy needs the MyDive app client"
            return res
        if cmd.verb == "type" and self.live and sys.platform == "darwin" and not self.background:
            text = str(cmd.args.get("text") or "")
            if text and any(ord(ch) > 127 or ch == "\n" for ch in text):
                return await self._paste_macos_text(cmd, text, res)
        if cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res
        if cmd.verb == "scroll":
            for axis in ("dx", "dy"):
                val = int(cmd.args.get(axis, 0))
                if abs(val) > 30:
                    val = int(round(val / 40.0)) or (1 if val > 0 else -1)
                cmd.args[axis] = max(-15, min(15, val))
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(cmd, mapping, deepcopy(self.held))
        except Exception as exc:
            res.error = str(exc)
            return res
        try:
            await self._post_events(res)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    async def _post_events(self, res: ExecResult) -> None:
        if self.live and self.yield_gate is not None and self.yield_gate.is_yielding():
            self._emit_pointer(0.0, 0.0, "hide", "")
            resumed = await self.yield_gate.wait_clear(self.killswitch)
            if self.killswitch.stopped:
                res.error = self.killswitch.reason or "stopped by kill switch"
                del res.events[:]
                return
            if resumed and self.yield_gate.needs_fresh_frame:
                res.error = USER_YIELDED_REOBSERVE
                del res.events[:]
                return
        prev: OSEvent | None = None
        count = self.user_event_count if self.live and res.command.verb == "type" else None
        before = count() if count is not None else 0
        posted = 0
        verb = res.command.verb
        has_mouse_act = any(e.kind in {"mouse_down", "mouse_up", "mouse_drag", "scroll"} for e in res.events)
        first_pt = next(((e.x, e.y) for e in res.events if e.x is not None and e.y is not None), None)
        if self.live and first_pt is not None:
            action_kind = {
                "click": "click",
                "double": "double",
                "drag": "drag",
                "scroll": "scroll",
                "move": "move",
                "el_press": "click",
                "el_focus": "click",
                "el_type": "type",
            }.get(verb, "move")
            action_label = {
                "click": "点击",
                "double": "双击",
                "drag": "拖拽",
                "scroll": "滚动",
                "move": "移动",
                "el_press": "点击",
                "el_focus": "聚焦",
                "el_type": "输入",
            }.get(verb, "")
            # Option C (SkyDive-style): smoothly glide OS pointer + custom visual cursor overlay
            # together to target, never freezing or warping back; yield immediately if user moves mouse.
            if not self.background and hasattr(self.backend, "glide_to"):
                glided = await asyncio.to_thread(
                    self.backend.glide_to,
                    first_pt[0],
                    first_pt[1],
                    speed=self.pointer_speed,
                    stop_check=lambda: self.killswitch.stopped or (self.yield_gate is not None and self.yield_gate.is_yielding()),
                    on_step=(lambda ix, iy: self._emit_pointer(ix, iy, "move", "")) if self.virtual_cursor else None,
                )
                if not glided or self.killswitch.stopped or (self.yield_gate is not None and self.yield_gate.is_yielding()):
                    if self.killswitch.stopped:
                        res.error = self.killswitch.reason or "stopped by kill switch"
                    elif self.yield_gate is not None and self.yield_gate.is_yielding():
                        self._emit_pointer(0.0, 0.0, "hide", "")
                        await self.yield_gate.wait_clear(self.killswitch)
                        res.error = (self.killswitch.reason or "stopped by kill switch") if self.killswitch.stopped else USER_YIELDED_REOBSERVE
                    else:
                        res.error = self.killswitch.reason or "stopped by kill switch"
                    del res.events[:]
                    return
            self._emit_pointer(first_pt[0], first_pt[1], action_kind, action_label)

        for index, ev in enumerate(res.events, 1):
            if self.killswitch.stopped:
                res.error = self.killswitch.reason or "stopped by kill switch"
                break
            if self.live and self.yield_gate is not None and self.yield_gate.is_yielding():
                self.release_all()
                self._emit_pointer(0.0, 0.0, "hide", "")
                await self.yield_gate.wait_clear(self.killswitch)
                res.error = (self.killswitch.reason or "stopped by kill switch") if self.killswitch.stopped else USER_YIELDED_REOBSERVE
                break
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if self.live and prev is not None and prev.kind == "mouse_move" and ev.kind == "mouse_down":
                await asyncio.sleep(0.015)  # let the target see hover before the press
            if self.killswitch.stopped:
                res.error = self.killswitch.reason or "stopped by kill switch"
                break
            if self.live and ev.x is not None and ev.y is not None and ev.kind in {"mouse_drag", "mouse_up"}:
                self._emit_pointer(ev.x, ev.y, "drag" if ev.kind == "mouse_drag" else "move", "")
            self.backend.post(ev)
            posted = index
            if self.live and ev.kind == "unicode":
                # Backends pace each chunk synchronously. Let queued stops run
                # before the next chunk or a following command such as Enter.
                await asyncio.sleep(0)
                if self.killswitch.stopped:
                    res.error = self.killswitch.reason or "stopped by kill switch"
                    break
                if count is not None and count() != before:
                    res.error = "typing interrupted by user input"
                    break
            if ev.kind == "key_down" and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
                # `hold mouse` goes down where the last move left the pointer.
                self.pressed_at = (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
            elif ev.kind == "mouse_up":
                self.held.button = None
                self.pressed_at = None
            if ev.x is not None and ev.y is not None:
                self.pointer = (ev.x, ev.y)
            prev = ev
        if self.live and res.error:
            # The CLI reports these events as posted. Omit the unsent tail.
            del res.events[posted:]

    async def _paste_macos_text(self, cmd: Command, text: str, res: ExecResult) -> ExecResult:
        """Paste non-ASCII / multiline text on macOS via in-process AppKit NSPasteboard + Cmd+V
        (<5ms, avoiding 3 subprocess forks to pbpaste/pbcopy)."""
        from ..commands import parse_line

        prev_clip: str | None = None
        pb = None
        try:
            from AppKit import NSPasteboard, NSPasteboardTypeString

            pb = NSPasteboard.generalPasteboard()
            old = pb.stringForType_(NSPasteboardTypeString)
            prev_clip = str(old) if old is not None else None
            pb.clearContents()
            pb.setString_forType_(text, NSPasteboardTypeString)
        except Exception:
            pb = None
            env = {**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
            try:
                r_get = subprocess.run(["/usr/bin/pbpaste"], capture_output=True, env=env, timeout=1.0)
                if r_get.returncode == 0:
                    prev_clip = r_get.stdout.decode("utf-8", errors="ignore")
                r_set = subprocess.run(
                    ["/usr/bin/pbcopy"], input=text.encode("utf-8"), capture_output=True, env=env, timeout=1.0
                )
                if r_set.returncode != 0:
                    raise RuntimeError("pbcopy failed")
            except Exception:
                res.events = plan_events(cmd, None, deepcopy(self.held))
                await self._post_events(res)
                res.posted_t = self.clock.now()
                res.injected = self.live and res.error is None
                return res

        paste_cmd = parse_line("press cmd+v")
        res.events = plan_events(paste_cmd, None, deepcopy(self.held))  # type: ignore[arg-type]
        try:
            await self._post_events(res)
            await asyncio.sleep(0.04)
        except BaseException:
            self.release_all()
            raise
        finally:
            if prev_clip is not None:
                try:
                    if pb is not None:
                        from AppKit import NSPasteboardTypeString

                        pb.clearContents()
                        pb.setString_forType_(prev_clip, NSPasteboardTypeString)
                    else:
                        env = {**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
                        subprocess.run(
                            ["/usr/bin/pbcopy"], input=prev_clip.encode("utf-8"), capture_output=True, env=env, timeout=1.0
                        )
                except Exception:
                    pass
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    def release_all(self) -> list[OSEvent]:
        """Let go of every held key and button: Esc twice, a stop, a failed
        line, a lost screen or the end of a run. A held mouse button is
        dragged back to where it went down and let go there, since a button
        fires where it is released. Posts even after the kill switch: it only
        lets go. A `release all` line from the planner is planned like any
        line and lets go where the pointer is."""
        back = self.pressed_at if self.held.button else None
        self.pressed_at = None
        evs = release_all(self.held)
        if back is not None:
            x, y = back
            evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                OSEvent("mouse_up", x, y, button=e.button) if e.kind == "mouse_up" else e for e in evs
            ]
            self.pointer = back
        for ev in evs:
            try:
                self.backend.post(ev)
            except Exception:
                pass
        return evs
