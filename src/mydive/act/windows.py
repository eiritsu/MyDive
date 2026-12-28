"""Live input injection on Windows via SendInput (ctypes, no new dependencies).

Every event carries OUR_TAG in dwExtraInfo so the low-level input hook can
tell agent input from real user input, like kCGEventSourceUserData on macOS.
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from .._win32 import OUR_TAG, ensure_dpi_aware
from .events import OSEvent
from .quartz import mark_agent_key, mark_agent_point

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, OUR_TAG)
    return inp


def _key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(vk, scan, flags, 0, OUR_TAG)
    return inp


def normalize_absolute(x: float, y: float, left: int, top: int, width: int, height: int) -> tuple[int, int]:
    """Virtual-screen pixel -> SendInput ABSOLUTE 0..65535 coordinates."""

    def axis(value: float, origin: int, span: int) -> int:
        if span <= 1:
            return 0
        scaled = round((value - origin) * 65535 / (span - 1))
        return max(0, min(65535, int(scaled)))

    return axis(x, left, width), axis(y, top, height)


# Canonical key names from act/keys.py -> Windows virtual-key codes.
VK_NAMES: dict[str, int] = {}
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_NAMES[_ch] = ord(_ch.upper())
for _ch in "0123456789":
    VK_NAMES[_ch] = ord(_ch)
VK_NAMES.update(
    {
        "=": 0xBB,
        "+": 0xBB,
        "-": 0xBD,
        "[": 0xDB,
        "]": 0xDD,
        "'": 0xDE,
        ";": 0xBA,
        "\\": 0xDC,
        ",": 0xBC,
        "/": 0xBF,
        ".": 0xBE,
        "`": 0xC0,
        "return": 0x0D,
        "tab": 0x09,
        "space": 0x20,
        "delete": 0x08,
        "escape": 0x1B,
        "forwarddelete": 0x2E,
        "home": 0x24,
        "end": 0x23,
        "pageup": 0x21,
        "pagedown": 0x22,
        "left": 0x25,
        "up": 0x26,
        "right": 0x27,
        "down": 0x28,
        "help": 0x2F,
        "capslock": 0x14,
        "f1": 0x70,
        "f2": 0x71,
        "f3": 0x72,
        "f4": 0x73,
        "f5": 0x74,
        "f6": 0x75,
        "f7": 0x76,
        "f8": 0x77,
        "f9": 0x78,
        "f10": 0x79,
        "f11": 0x7A,
        "f12": 0x7B,
        "volumeup": 0xAF,
        "volumedown": 0xAE,
        "mute": 0xAD,
        # Meta/Super is called cmd in the shared grammar; option is Alt.
        "cmd": 0x5B,
        "shift": 0xA0,
        "option": 0xA4,
        "control": 0xA2,
        "rightcmd": 0x5C,
        "rightshift": 0xA1,
        "rightoption": 0xA5,
        "rightcontrol": 0xA3,
    }
)

EXTENDED_VKS = frozenset(
    {0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x90, 0x2C, 0x91, 0x5B, 0x5C, 0xA3, 0xA5}
)

BUTTON_DOWN = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN, "middle": MOUSEEVENTF_MIDDLEDOWN}
BUTTON_UP = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP, "middle": MOUSEEVENTF_MIDDLEUP}


class WindowsBackend:
    name = "sendinput"

    def __init__(self, *, background: bool = False, virtual_cursor: bool = False) -> None:
        ensure_dpi_aware()
        self.background = background
        self.virtual_cursor = virtual_cursor
        self.target_hwnd: int | None = None
        self._last_bg_point: tuple[float, float] | None = None
        self._buttons_down: set[str] = set()
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = wintypes.UINT

    def cursor_position(self) -> tuple[float, float] | None:
        try:
            pt = wintypes.POINT()
            if self._user32.GetCursorPos(ctypes.byref(pt)):
                return float(pt.x), float(pt.y)
        except Exception:
            pass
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
        """SkyDive-style smooth pointer glide using OUR_TAG-stamped SendInput moves.

        Never warps back afterward; yields immediately if `stop_check()` trips.
        """
        if self.background:
            self._last_bg_point = (float(tx), float(ty))
            return True
        import math

        cur = self.cursor_position()
        sx, sy = cur if cur is not None else (float(tx), float(ty))
        dx, dy = float(tx) - sx, float(ty) - sy
        dist = math.hypot(dx, dy)
        if dist <= 6.0:
            if stop_check and stop_check():
                return False
            mark_agent_point(float(tx), float(ty))
            self._dispatch(self._move_inputs(float(tx), float(ty)))
            self._last_bg_point = (float(tx), float(ty))
            if on_step:
                on_step(float(tx), float(ty))
            return True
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
            t = i / steps
            eased = 1.0 - (1.0 - t) ** 3
            ix = sx + dx * eased
            iy = sy + dy * eased
            mark_agent_point(ix, iy)
            self._dispatch(self._move_inputs(ix, iy))
            self._last_bg_point = (ix, iy)
            if on_step:
                on_step(ix, iy)
            if i < steps:
                time.sleep(dt)
        return True

    def _resolve_hwnd(self, x: float | None = None, y: float | None = None) -> int | None:
        if x is not None and y is not None:
            pt = wintypes.POINT(int(round(x)), int(round(y)))
            hwnd = int(self._user32.WindowFromPoint(pt) or 0)
            if hwnd:
                self.target_hwnd = hwnd
                return hwnd
        return self.target_hwnd

    def _post_bg(self, e: OSEvent) -> bool:
        """Best-effort Windows background delivery via PostMessageW (real cursor stays put)."""
        WM_MOUSEMOVE = 0x0200
        WM_LBUTTONDOWN = 0x0201
        WM_LBUTTONUP = 0x0202
        WM_RBUTTONDOWN = 0x0204
        WM_RBUTTONUP = 0x0205
        WM_MBUTTONDOWN = 0x0207
        WM_MBUTTONUP = 0x0208
        WM_MOUSEWHEEL = 0x020A
        WM_KEYDOWN = 0x0100
        WM_KEYUP = 0x0101
        WM_CHAR = 0x0102

        if e.kind in {"mouse_move", "mouse_drag", "mouse_down", "mouse_up", "scroll"}:
            x, y = (e.x, e.y) if e.x is not None and e.y is not None else (self._last_bg_point or (None, None))
            hwnd = self._resolve_hwnd(x, y)
            if not hwnd or x is None or y is None:
                return False
            self._last_bg_point = (x, y)
            pt = wintypes.POINT(int(round(x)), int(round(y)))
            self._user32.ScreenToClient(hwnd, ctypes.byref(pt))
            lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
            if e.kind in {"mouse_move", "mouse_drag"}:
                self._user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0x0001 if e.kind == "mouse_drag" else 0, lparam)
            elif e.kind == "mouse_down":
                msg, wp = {"left": (WM_LBUTTONDOWN, 0x0001), "right": (WM_RBUTTONDOWN, 0x0002), "middle": (WM_MBUTTONDOWN, 0x0010)}.get(e.button, (WM_LBUTTONDOWN, 0x0001))
                self._user32.PostMessageW(hwnd, msg, wp, lparam)
            elif e.kind == "mouse_up":
                msg = {"left": WM_LBUTTONUP, "right": WM_RBUTTONUP, "middle": WM_MBUTTONUP}.get(e.button, WM_LBUTTONUP)
                self._user32.PostMessageW(hwnd, msg, 0, lparam)
            elif e.kind == "scroll" and e.dy:
                wp = ((int(e.dy * WHEEL_DELTA) & 0xFFFF) << 16)
                scr_lp = ((int(round(y)) & 0xFFFF) << 16) | (int(round(x)) & 0xFFFF)
                self._user32.PostMessageW(hwnd, WM_MOUSEWHEEL, wp, scr_lp)
            return True

        hwnd = self._resolve_hwnd()
        if not hwnd:
            return False
        if e.kind in {"key_down", "key_up"}:
            vk = VK_NAMES.get(e.key or "")
            if vk is None:
                return False
            scan = int(self._user32.MapVirtualKeyW(vk, 0)) & 0xFF
            lparam = (1 | (scan << 16)) if e.kind == "key_down" else (0xC0000001 | (scan << 16))
            self._user32.PostMessageW(hwnd, WM_KEYDOWN if e.kind == "key_down" else WM_KEYUP, vk, lparam)
            return True
        if e.kind == "unicode":
            text = (e.text or "").replace("\r\n", "\n")
            for ch in text:
                if ch in ("\n", "\r"):
                    self._user32.PostMessageW(hwnd, WM_KEYDOWN, 0x0D, 0)
                    self._user32.PostMessageW(hwnd, WM_KEYUP, 0x0D, 0)
                else:
                    units = ch.encode("utf-16-le")
                    for i in range(0, len(units), 2):
                        cu = units[i] | (units[i + 1] << 8)
                        self._user32.PostMessageW(hwnd, WM_CHAR, cu, 0)
            time.sleep(0.004)
            return True
        return False

    def _dispatch(self, inputs: list[INPUT]) -> None:
        if not inputs:
            return
        array = (INPUT * len(inputs))(*inputs)
        sent = self._user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            err = ctypes.get_last_error()
            raise OSError(
                err or 1,
                f"SendInput failed ({sent}/{len(inputs)} events); the target window may be elevated (UIPI)",
            )

    def _virtual_screen(self) -> tuple[int, int, int, int]:
        metrics = self._user32.GetSystemMetrics
        return (
            metrics(SM_XVIRTUALSCREEN),
            metrics(SM_YVIRTUALSCREEN),
            metrics(SM_CXVIRTUALSCREEN),
            metrics(SM_CYVIRTUALSCREEN),
        )

    def _move_inputs(self, x: float, y: float) -> list[INPUT]:
        left, top, width, height = self._virtual_screen()
        nx, ny = normalize_absolute(x, y, left, top, width, height)
        return [_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)]

    def _vk_inputs(self, vk: int, up: bool) -> list[INPUT]:
        scan = int(self._user32.MapVirtualKeyW(vk, 0)) & 0xFF  # MAPVK_VK_TO_VSC
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        return [_key_input(vk=vk, scan=scan, flags=flags)]

    def post(self, e: OSEvent) -> None:
        if e.kind == "sleep":
            time.sleep(e.ms / 1000.0)
            return
        if self.background and self._post_bg(e):
            return
        if e.kind in {"mouse_move", "mouse_drag", "mouse_down", "mouse_up", "scroll"}:
            inputs: list[INPUT] = []
            # Mouse down/up and scroll act at the cursor: position it first when
            # the event carries coordinates, matching QuartzBackend's placement.
            mark_pt: tuple[float, float] | None = None
            if e.x is not None and e.y is not None:
                self._last_bg_point = (e.x, e.y)
                mark_pt = (float(e.x), float(e.y))
                inputs += self._move_inputs(e.x, e.y)
            elif self.virtual_cursor and self._last_bg_point is not None and e.kind in {"mouse_down", "mouse_up", "scroll"}:
                mark_pt = (float(self._last_bg_point[0]), float(self._last_bg_point[1]))
                inputs += self._move_inputs(self._last_bg_point[0], self._last_bg_point[1])
            elif self._last_bg_point is not None:
                mark_pt = (float(self._last_bg_point[0]), float(self._last_bg_point[1]))
            else:
                cur_pt = self.cursor_position()
                if cur_pt is not None:
                    mark_pt = cur_pt
            if e.kind == "mouse_down":
                if e.button not in BUTTON_DOWN:
                    raise ValueError(f"unknown mouse button {e.button!r}")
                self._buttons_down.add(e.button)
                inputs.append(_mouse_input(BUTTON_DOWN[e.button]))
            elif e.kind == "mouse_up":
                if e.button not in BUTTON_UP:
                    raise ValueError(f"unknown mouse button {e.button!r}")
                self._buttons_down.discard(e.button)
                inputs.append(_mouse_input(BUTTON_UP[e.button]))
            elif e.kind == "scroll":
                # Smooth eased multi-tick wheel scrolling (~90-110ms) so chats and web pages glide smoothly
                # and hit-testing completes reliably before virtual-cursor restore.
                import math

                if inputs:
                    if mark_pt is not None:
                        mark_agent_point(mark_pt[0], mark_pt[1])
                    self._dispatch(inputs)
                    inputs = []
                    time.sleep(0.010)
                total_y = int(round(e.dy * WHEEL_DELTA * 1.05)) if e.dy else 0
                total_x = int(round(-e.dx * WHEEL_DELTA * 1.05)) if e.dx else 0
                steps = max(6, min(10, max(abs(e.dy), abs(e.dx)) + 2))
                weights = [math.sin(math.pi * (i + 0.5) / steps) for i in range(steps)]
                wsum = sum(weights) or 1.0

                def _split_w(total: int) -> list[int]:
                    if not total:
                        return [0] * steps
                    ints = [int(round(total * w / wsum)) for w in weights]
                    diff = total - sum(ints)
                    if diff:
                        ints[steps // 2] += diff
                    return ints

                wy = _split_w(total_y)
                wx = _split_w(total_x)
                for idx in range(steps):
                    tick: list[INPUT] = []
                    if wy[idx]:
                        tick.append(_mouse_input(MOUSEEVENTF_WHEEL, data=wy[idx]))
                    if wx[idx]:
                        tick.append(_mouse_input(MOUSEEVENTF_HWHEEL, data=wx[idx]))
                    if tick:
                        if mark_pt is not None:
                            mark_agent_point(mark_pt[0], mark_pt[1])
                        self._dispatch(tick)
                        if idx < steps - 1:
                            time.sleep(0.011)
                return
            if mark_pt is not None:
                mark_agent_point(mark_pt[0], mark_pt[1])
            self._dispatch(inputs)
            return
        if e.kind in {"key_down", "key_up"}:
            vk = VK_NAMES.get(e.key or "")  # already canonicalized by the parser
            if vk is None:
                raise ValueError(f"unavailable key on Windows: {e.key!r}")
            mark_agent_key(vk)
            self._dispatch(self._vk_inputs(vk, up=e.kind == "key_up"))
            return
        if e.kind == "unicode":
            # Line breaks and tabs go as VK_RETURN / VK_TAB: most Windows controls
            # ignore a KEYEVENTF_UNICODE LF or TAB. Everything else is UTF-16 units.
            text = (e.text or "").replace("\r\n", "\n")
            inputs = []
            for ch in text:
                vk = VK_NAMES["return"] if ch in ("\n", "\r") else VK_NAMES["tab"] if ch == "\t" else None
                if vk is not None:
                    mark_agent_key(vk)
                    inputs.extend(self._vk_inputs(vk, up=False))
                    inputs.extend(self._vk_inputs(vk, up=True))
                    continue
                units = ch.encode("utf-16-le")
                for i in range(0, len(units), 2):
                    code_unit = units[i] | (units[i + 1] << 8)
                    inputs.append(_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE))
                    inputs.append(_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
            if inputs:
                mark_agent_key(0)
            self._dispatch(inputs)
            if inputs:
                time.sleep(0.004)
            return
        raise ValueError(f"unknown event kind {e.kind}")
