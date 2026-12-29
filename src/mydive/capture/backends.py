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
        apps = [
            a
            for a in content.applications()
            if a.bundleIdentifier() in self.exclude
            or (self.exclude and str(a.applicationName() or "") in {"MyDive", "Electron"})
        ]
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
        target, q = max(1120, min(logical, 1280)), 76
    elif speed <= 0.2:
        target, q = max(1600, min(int(round(logical * 1.4)), 2048)), 88
    else:
        target, q = max(1280, min(logical, 1440)), 80
    return max(640, min(physical, target)), q


class SCStreamBackend:
    """Persistent macOS ScreenCaptureKit SCStream backend (<5ms cached grabs).

    Excludes MyDive's own floating UI at the WindowServer compositor level via
    SCContentFilter(excludingApplications=[...]), mirroring Skydive's native
    streaming capture pipeline.
    """

    name = "scstream"

    def __init__(self, exclude_bundle_ids: list[str] | None = None, shows_cursor: bool = True, fps: int = 10):
        import CoreMedia  # noqa: F401
        import Quartz  # noqa: F401
        import ScreenCaptureKit  # noqa: F401
        import objc  # noqa: F401

        self.exclude = set(exclude_bundle_ids or [])
        self.shows_cursor = shows_cursor
        self.fps = max(1, min(30, int(fps)))
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._latest_img: Image.Image | None = None
        self._stream_error: str | None = None
        self._stream = None
        self._delegate = None
        self._ci_ctx = None
        self._active_key: tuple[int, int, int] | None = None

    def _build_filter(self, display: DisplayGeometry):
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
        sc_display = next((d for d in content.displays() if int(d.displayID()) == display.display_id), None)
        if sc_display is None:
            raise CaptureError(f"display {display.display_id} not shareable")
        apps = [
            a
            for a in content.applications()
            if a.bundleIdentifier() in self.exclude
            or (self.exclude and str(a.applicationName() or "") in {"MyDive", "Electron"})
        ]
        return SCK.SCContentFilter.alloc().initWithDisplay_excludingApplications_exceptingWindows_(
            sc_display, apps, []
        )

    def _make_delegate(self, width: int, height: int):
        import CoreMedia as CM
        import Quartz as Q
        import ScreenCaptureKit as SCK
        import objc
        from Foundation import NSObject

        owner = self
        owner._ci_ctx = None
        cls_name = f"MyDiveSCStreamOutput_{id(owner):x}"

        def _did_output(self_obj, _stream, sample_buffer, output_type):
            if int(output_type) != int(SCK.SCStreamOutputTypeScreen):
                return
            try:
                with objc.autorelease_pool():
                    pb = CM.CMSampleBufferGetImageBuffer(sample_buffer)
                    if pb is None:
                        return
                    pw = int(Q.CVPixelBufferGetWidth(pb) or width)
                    ph = int(Q.CVPixelBufferGetHeight(pb) or height)
                    img = None
                    # Direct 32BGRA CVPixelBuffer read: zero CIContext/Metal texture leak (+0 MB/frame)
                    if Q.CVPixelBufferLockBaseAddress(pb, Q.kCVPixelBufferLock_ReadOnly) == 0:
                        try:
                            bpr = int(Q.CVPixelBufferGetBytesPerRow(pb) or 0)
                            base = Q.CVPixelBufferGetBaseAddress(pb)
                            if base is not None and bpr >= pw * 4 and pw > 0 and ph > 0:
                                raw = bytes(base.as_buffer(bpr * ph))
                                img = Image.frombuffer("RGB", (pw, ph), raw, "raw", "BGRX", bpr, 1).copy()
                        finally:
                            Q.CVPixelBufferUnlockBaseAddress(pb, Q.kCVPixelBufferLock_ReadOnly)
                    if img is None:
                        if owner._ci_ctx is None:
                            owner._ci_ctx = Q.CIContext.contextWithOptions_(
                                {Q.kCIContextCacheIntermediates: False, Q.kCIContextUseSoftwareRenderer: True}
                            )
                        ci = Q.CIImage.imageWithCVImageBuffer_(pb)
                        cg = owner._ci_ctx.createCGImage_fromRect_(ci, Q.CGRectMake(0, 0, pw, ph))
                        if cg is None:
                            return
                        img = _cgimage_to_pil(cg)
                        owner._ci_ctx.clearCaches()
                    with owner._lock:
                        owner._latest_img = img
                    owner._ready.set()
            except Exception as exc:
                with owner._lock:
                    if owner._stream_error is None:
                        owner._stream_error = str(exc)
                owner._ready.set()

        def _did_stop(self_obj, _stream, error):
            with owner._lock:
                owner._stream_error = str(error) if error is not None else "stream stopped"
            owner._ready.set()

        cls = type(
            cls_name,
            (NSObject,),
            {
                "stream_didOutputSampleBuffer_ofType_": _did_output,
                "stream_didStopWithError_": _did_stop,
            },
        )
        return cls.alloc().init()

    def _start_stream(self, display: DisplayGeometry, w: int, h: int) -> None:
        import CoreMedia as CM
        import Quartz as Q
        import ScreenCaptureKit as SCK

        self.close()
        filt = self._build_filter(display)
        cfg = SCK.SCStreamConfiguration.alloc().init()
        cfg.setWidth_(w)
        cfg.setHeight_(h)
        cfg.setShowsCursor_(self.shows_cursor)
        cfg.setScalesToFit_(True)
        cfg.setPixelFormat_(Q.kCVPixelFormatType_32BGRA)
        cfg.setMinimumFrameInterval_(CM.CMTimeMake(1, self.fps))
        cfg.setQueueDepth_(3)
        delegate = self._make_delegate(w, h)
        stream = SCK.SCStream.alloc().initWithFilter_configuration_delegate_(filt, cfg, delegate)
        ok, err = stream.addStreamOutput_type_sampleHandlerQueue_error_(
            delegate, SCK.SCStreamOutputTypeScreen, None, None
        )
        if not ok:
            raise CaptureError(f"SCStream addStreamOutput failed: {err}")
        done = threading.Event()
        start_err: list = [None]

        def _started(error):
            start_err[0] = error
            done.set()

        stream.startCaptureWithCompletionHandler_(_started)
        if not done.wait(3.0) or start_err[0] is not None:
            raise CaptureError(f"SCStream start failed: {start_err[0]}")
        self._stream = stream
        self._delegate = delegate
        self._active_key = (int(display.display_id), w, h)
        self._stream_error = None
        self._ready.clear()

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        w, h = fit_size(int(display.width_pt * display.scale), int(display.height_pt * display.scale), max_edge)
        key = (int(display.display_id), w, h)
        if self._stream is None or self._active_key != key:
            self._start_stream(display, w, h)
        if not self._ready.is_set():
            self._ready.wait(1.5)
        with self._lock:
            err = self._stream_error
            img = self._latest_img
        if img is None:
            raise CaptureError(err or "SCStream produced no frames")
        if err:
            raise CaptureError(err)
        return img.copy()

    def close(self) -> None:
        stream = self._stream
        self._stream = None
        self._delegate = None
        self._active_key = None
        self._latest_img = None
        self._ready.clear()
        if stream is not None:
            done = threading.Event()
            try:
                stream.stopCaptureWithCompletionHandler_(lambda _e: done.set())
                done.wait(1.0)
            except Exception:
                pass


class _SCKWithElectronFallback:
    """3-tier macOS capture backend:
      1. Persistent SCStreamBackend (<5ms grab + WindowServer exclusion of MyDive)
      2. One-shot SCKBackend (WindowServer exclusion of MyDive)
      3. ElectronCaptureBackend (desktopCapturer fallback)
    """

    name = "scstream+fallback"

    def __init__(self, exclude_bundle_ids: list[str] | None = None):
        self._exclude = exclude_bundle_ids
        self._tiers: list = []
        for factory in (SCStreamBackend, SCKBackend, ElectronCaptureBackend):
            try:
                self._tiers.append(factory(exclude_bundle_ids))
            except Exception:
                pass
        if not self._tiers:
            raise CaptureError("no macOS capture backend available")
        self._idx = 0

    @property
    def active_backend_name(self) -> str:
        if 0 <= self._idx < len(self._tiers):
            return getattr(self._tiers[self._idx], "name", self.name)
        return self.name

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        last_exc: Exception | None = None
        while self._idx < len(self._tiers):
            tier = self._tiers[self._idx]
            try:
                img = tier.grab(display, max_edge)
                self.name = getattr(tier, "name", self.name)
                return img
            except Exception as exc:
                last_exc = exc
                close = getattr(tier, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
                self._idx += 1
        raise CaptureError(f"all macOS capture backends failed: {last_exc}") from last_exc

    def close(self) -> None:
        for tier in self._tiers:
            close = getattr(tier, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        self._tiers.clear()


def make_backend(prefer: str = "auto", exclude_bundle_ids: list[str] | None = None):
    errors = []
    if sys.platform == "win32":
        if prefer in ("sck", "screencapturekit"):
            raise CaptureError("sck is macOS-only; use --capture-backend mss on Windows")
        if prefer == "auto":
            prefer = "mss"
    if (
        sys.platform == "darwin"
        and prefer == "auto"
        and exclude_bundle_ids
        and os.environ.get("MYDIVE_CAPTURE_URL")
    ):
        try:
            return _SCKWithElectronFallback(exclude_bundle_ids)
        except Exception as exc:
            errors.append(f"sck+electron: {exc}")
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
