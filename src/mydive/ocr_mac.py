"""On-device macOS OCR. Call recognize in a worker, e.g. via asyncio.to_thread."""

from .types import Frame


def _pixel_box(box, width: int, height: int) -> tuple[int, int, int, int] | None:
    """Convert a normalized Vision CGRect (bottom left) to clipped frame pixels."""
    (x, y), (w, h) = box
    left = max(0, round(x * width))
    top = max(0, round((1 - y - h) * height))
    right = min(width, round((x + w) * width))
    bottom = min(height, round((1 - y) * height))
    if right <= left or bottom <= top:
        return None
    return left, top, right - left, bottom - top


def _lines(observations, frame: Frame) -> list[dict]:
    lines = []
    for observation in observations:
        candidates = observation.topCandidates_(1)
        if not candidates:
            continue
        best = candidates[0]
        title = str(best.string()).strip()
        box = _pixel_box(observation.boundingBox(), frame.width, frame.height)
        if not title or box is None:
            continue
        x, y, w, h = box
        lines.append({
            "title": title, "x": x, "y": y, "w": w, "h": h,
            "confidence": float(best.confidence()),
        })
    return lines


def recognize(frame: Frame) -> list[dict]:
    """Recognize Chinese and English lines in memory; [] means no text was found."""
    if not frame.jpeg or frame.width <= 0 or frame.height <= 0:
        raise RuntimeError("Invalid frame for Apple Vision OCR")

    try:
        import Vision
        import objc
        from Foundation import NSData, NSDictionary

        # A Python worker thread has no per-request Cocoa autorelease pool.
        with objc.autorelease_pool():
            request = Vision.VNRecognizeTextRequest.alloc().init()
            request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
            request.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
            request.setUsesLanguageCorrection_(True)
            data = NSData.dataWithBytes_length_(frame.jpeg, len(frame.jpeg))
            # PyObjC on macOS 27 rejects a native Python dict here with
            # NSInvalidArgumentException ("key does not exist"). Use an
            # Objective-C NSDictionary for the empty options map.
            handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, NSDictionary.dictionary())
            ok, error = handler.performRequests_error_([request], None)
            if not ok or error is not None:
                raise RuntimeError("Apple Vision OCR failed to process the frame")
            observations = request.results()
            if observations is None:
                raise RuntimeError("Apple Vision OCR results unavailable")
            return _lines(observations, frame)
    except ImportError as exc:
        raise RuntimeError("Apple Vision OCR requires pyobjc-framework-Vision on macOS") from exc
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("Apple Vision OCR unavailable") from exc
