"""Screen grab backends. Each returns a PIL image already at the target size.

- ScreenCaptureKit (macOS 14+): SCScreenshotManager with an SCContentFilter
  that can exclude apps by bundle id. The GPU scales to the target size, so a
  5K display costs about the same as a 1280 px one.
- mss: portable fallback (CGWindowListCreateImage on macOS). Scales on CPU.
"""

from __future__ import annotations

import http.client
import io
import os
import sys
import threading
import time
from urllib.parse import urlsplit

from PIL import Image

from ..types import DisplayGeometry
from .gate import downscale, fit_size


class CaptureError(RuntimeError):
    pass


def _cgimage_to_pil(cgimage) -> Image.Image:
    import Quartz as Q

    w = Q.CGImageGetWidth(cgimage)
    h = Q.CGImageGetHeight(cgimage)
    bpr = Q.CGImageGetBytesPerRow(cgimage)
    data = Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(cgimage))
    img = Image.frombuffer("RGBA", (w, h), bytes(data), "raw", "BGRA", bpr, 1)
    return img.convert("RGB")


def _wait(fn, timeout: float = 5.0):
    """Call an ObjC API that takes a completion handler; block for its result."""
    done = threading.Event()
    box: dict = {}

    def handler(*args):
        box["args"] = args
        done.set()

    fn(handler)
    if not done.wait(timeout):
        raise CaptureError("ScreenCaptureKit timed out")
    return box["args"]


class SCKBackend:
    name = "screencapturekit"

    def __init__(self, exclude_bundle_ids: list[str] | None = None, shows_cursor: bool = True):
        import ScreenCaptureKit  # noqa: F401  (import check)

        self.exclude = set(exclude_bundle_ids or [])
        self.shows_cursor = shows_cursor
        self._filter = None
        self._filter_display: int | None = None
        self._filter_at = 0.0

    def _content(self):
        import ScreenCaptureKit as SCK

        content, error = _wait(
            lambda h: (
                SCK.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                    False, True, h
                )
            )
        )
        if content is None:
            raise CaptureError(f"no shareable content (Screen Recording permission?): {error}")
        return content

    def _get_filter(self, display: DisplayGeometry):
        import ScreenCaptureKit as SCK

        now = time.monotonic()
        if self._filter is not None and self._filter_display == display.display_id and now - self._filter_at < 5.0:
            return self._filter
        content = self._content()
        sc_display = next((d for d in content.displays() if int(d.displayID()) == display.display_id), None)
        if sc_display is None:
            raise CaptureError(f"display {display.display_id} not shareable")
        apps = [a for a in content.applications() if a.bundleIdentifier() in self.exclude]
        self._filter = SCK.SCContentFilter.alloc().initWithDisplay_excludingApplications_exceptingWindows_(
            sc_display, apps, []
        )
        self._filter_display = display.display_id
        self._filter_at = now
        return self._filter

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        import ScreenCaptureKit as SCK

        filt = self._get_filter(display)
        w, h = fit_size(int(display.width_pt * display.scale), int(display.height_pt * display.scale), max_edge)
        cfg = SCK.SCStreamConfiguration.alloc().init()
        cfg.setWidth_(w)
        cfg.setHeight_(h)
        cfg.setShowsCursor_(self.shows_cursor)
        cfg.setScalesToFit_(True)
        image, error = _wait(
            lambda hnd: SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(filt, cfg, hnd)
        )
        if image is None:
            raise CaptureError(f"capture failed: {error}")
        return _cgimage_to_pil(image)


class MSSBackend:
    name = "mss"

    def __init__(self) -> None:
        import mss

        # mss objects are thread-affine on Windows (capture runs on the
        # Capturer thread), so create one per grab instead of sharing it.
        self._mss = mss.MSS

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        region = {
            "left": int(display.x),
            "top": int(display.y),
            "width": int(display.width_pt),
            "height": int(display.height_pt),
        }
        with self._mss() as sct:
            shot = sct.grab(region)
        # ScreenShot.bgra copies the whole buffer. Pillow can read raw directly
        # and still give us an independent RGB image.
        pixels = getattr(shot, "raw", None)
        if pixels is None:
            pixels = shot.bgra
        img = Image.frombytes("RGB", shot.size, pixels, "raw", "BGRX")
        return downscale(img, max_edge)


class ElectronCaptureBackend:
    """Capture displays via the Electron main process (ai.mydive.app) on macOS
    so ScreenCaptureKit/TCC always attributes capture to the .app bundle."""

    name = "electron"

    def __init__(self, exclude_bundle_ids: list[str] | None = None):
        url = os.environ.get("MYDIVE_CAPTURE_URL", "").strip()
        if not url:
            raise CaptureError("MYDIVE_CAPTURE_URL not set")
        parsed = urlsplit(url)
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or 80
        self._token = os.environ.get("MYDIVE_CAPTURE_TOKEN", "").strip()
        self.exclude = bool(exclude_bundle_ids)
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None

    def _get_conn(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = http.client.HTTPConnection(self._host, self._port, timeout=5.0)
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        w, h = fit_size(int(display.width_pt * display.scale), int(display.height_pt * display.scale), max_edge)
        qs = f"/capture?display_id={int(display.display_id)}&w={w}&h={h}&exclude_own={1 if self.exclude else 0}"
        headers = {"Connection": "keep-alive"}
        if self._token:
            headers["X-MyDive-Token"] = self._token
        last_exc: Exception | None = None
        fmt = ""
        rw = rh = 0
        with self._lock:
            for _ in range(2):
                conn = self._get_conn()
                try:
                    conn.request("GET", qs, headers=headers)
                    res = conn.getresponse()
                    body = res.read()
                    status = res.status
                    fmt = (res.getheader("X-Format") or "").lower()
                    rw = int(res.getheader("X-Width") or 0)
                    rh = int(res.getheader("X-Height") or 0)
                    break
                except Exception as exc:
                    last_exc = exc
                    try:
                        conn.close()
                    except Exception:
                        pass
                    self._conn = None
            else:
                raise CaptureError(f"electron capture failed: {last_exc}") from last_exc
        if status != 200 or not body:
            detail = body.decode("utf-8", errors="ignore").strip() if body else f"HTTP {status}"
            raise CaptureError(detail or f"electron capture HTTP {status}")
        if fmt == "bgra" and rw > 0 and rh > 0 and len(body) == rw * rh * 4:
            return Image.frombytes("RGB", (rw, rh), body, "raw", "BGRX")
        img = Image.open(io.BytesIO(body))
        img.load()
        return img.convert("RGB")


def adaptive_max_edge(display: DisplayGeometry, speed: float = 0.5) -> tuple[int, int]:
    """Choose (max_edge, jpeg_quality) adaptively from the display's logical & physical size.

    Never upscales past the display's native physical resolution while keeping
    small CJK text sharp on Retina / 2K / 4K monitors.
    """
    logical = int(round(max(display.width_pt, display.height_pt)))
    physical = int(round(max(display.width_pt * display.scale, display.height_pt * display.scale)))
    if speed >= 0.8:
        target, q = max(1280, min(logical, 1600)), 82
    elif speed <= 0.2:
        target, q = max(1600, min(int(round(logical * 1.5)), 2560)), 90
    else:
        target, q = max(1440, min(int(round(logical * 1.25)), 2048)), 86
    return max(640, min(physical, target)), q


def make_backend(prefer: str = "auto", exclude_bundle_ids: list[str] | None = None):
    errors = []
    if sys.platform == "win32":
        if exclude_bundle_ids:
            raise CaptureError("--exclude-app requires macOS. Windows captures the entire selected display.")
        if prefer in ("sck", "screencapturekit"):
            raise CaptureError("sck is macOS-only; use --capture-backend mss on Windows")
        if prefer == "auto":
            prefer = "mss"
    if sys.platform == "darwin" and prefer in ("auto", "electron") and os.environ.get("MYDIVE_CAPTURE_URL"):
        try:
            return ElectronCaptureBackend(exclude_bundle_ids)
        except Exception as exc:
            errors.append(f"electron: {exc}")
    if prefer in ("auto", "sck", "screencapturekit"):
        try:
            return SCKBackend(exclude_bundle_ids)
        except Exception as exc:  # pyobjc missing or macOS < 14
            errors.append(f"sck: {exc}")
    if prefer in ("auto", "mss"):
        try:
            return MSSBackend()
        except Exception as exc:
            errors.append(f"mss: {exc}")
    raise CaptureError("; ".join(errors) or f"unknown capture backend {prefer}")
