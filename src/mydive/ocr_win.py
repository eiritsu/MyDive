"""Local Windows.Media.Ocr for one JPEG frame. No screen capture or file I/O."""

from __future__ import annotations

import asyncio
import ctypes
import io
import math
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from .types import Frame


# The thread starts on first submit. Keep WinRT and its event loop off the
# calling thread, even if the synchronous entry point is used from an STA.
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mydive-win-ocr")


def _lines(result, width: int, height: int) -> list[dict]:
    """WinRT reports only word boxes, in top-left bitmap pixels."""
    lines = []
    for line in result.lines:
        title = line.text.strip()
        if not title:
            continue
        left, top, right, bottom = width, height, 0, 0
        for word in line.words:
            r = word.bounding_rect
            if r.width <= 0 or r.height <= 0:
                continue
            left, top = min(left, math.floor(r.x)), min(top, math.floor(r.y))
            right, bottom = max(right, math.ceil(r.x + r.width)), max(bottom, math.ceil(r.y + r.height))
        x, y = max(0, left), max(0, top)
        w, h = min(width, right) - x, min(height, bottom) - y
        if w > 0 and h > 0:
            lines.append({"title": title, "x": x, "y": y, "w": w, "h": h})
    return lines


async def _recognize(frame: Frame) -> list[dict]:
    from PIL import Image
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("No Windows OCR language pack available for the user profile")
    with Image.open(io.BytesIO(frame.jpeg), formats=("JPEG", "PNG")) as image:
        if image.size != (frame.width, frame.height):
            raise RuntimeError("Windows OCR frame dimensions do not match the JPEG")
        # Gray8 is accepted by OcrEngine and needs just one byte per pixel.
        with closing(DataWriter()) as writer:
            writer.write_bytes(image.convert("L").tobytes())
            buffer = writer.detach_buffer()
    bitmap = SoftwareBitmap.create_copy_from_buffer(buffer, BitmapPixelFormat.GRAY8, frame.width, frame.height)
    with closing(bitmap):
        result = await engine.recognize_async(bitmap)
        return _lines(result, frame.width, frame.height)


def _run(frame: Frame) -> list[dict]:
    # Initialize this worker as a multithreaded WinRT apartment. Both S_OK
    # and S_FALSE are successful and must be balanced with RoUninitialize.
    combase = ctypes.WinDLL("combase")
    if combase.RoInitialize(1) < 0:  # RO_INIT_MULTITHREADED
        raise RuntimeError("Windows OCR could not initialize WinRT")
    try:
        return asyncio.run(_recognize(frame))
    finally:
        combase.RoUninitialize()


def recognize(frame: Frame) -> list[dict]:
    """Return OCR lines in screenshot pixels; an empty list means no text."""
    try:
        return _worker.submit(_run, frame).result()
    except asyncio.CancelledError as exc:
        raise RuntimeError("Windows OCR recognition was cancelled") from exc
    except ImportError as exc:
        raise RuntimeError("Windows OCR requires the PyWinRT imaging, streams and OCR packages") from exc
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("Windows OCR is unavailable or could not recognize this frame") from exc
