from __future__ import annotations

import base64
import io
from typing import Any


MAX_SCREENSHOT_BYTES = 768_000
MAX_SCREENSHOT_SIDE = 1_600
MAX_SCREENSHOT_PIXELS = 33_554_432
MAX_SCREENSHOT_DIMENSION = 8_192


def capture_window_image(window: Any) -> dict[str, Any]:
    """Capture one UIA window as a bounded, provider-neutral JPEG attachment."""
    capture = getattr(window, "capture_as_image", None)
    if not callable(capture):
        raise RuntimeError("This Windows UI Automation backend cannot capture window screenshots.")
    source_image = capture()
    image = source_image
    try:
        original_width, original_height = image.size
        if original_width <= 0 or original_height <= 0:
            raise ValueError("The window returned an empty screenshot.")
        if (
            original_width > MAX_SCREENSHOT_DIMENSION
            or original_height > MAX_SCREENSHOT_DIMENSION
            or original_width * original_height > MAX_SCREENSHOT_PIXELS
        ):
            raise ValueError("The window screenshot exceeds Jarvis's capture pixel limit.")
        image.thumbnail((MAX_SCREENSHOT_SIDE, MAX_SCREENSHOT_SIDE))
        if image.mode != "RGB":
            image = image.convert("RGB")

        encoded = b""
        for quality in (78, 68, 58, 48):
            buffer = io.BytesIO()
            try:
                image.save(buffer, format="JPEG", quality=quality, optimize=True)
                encoded = buffer.getvalue()
            finally:
                buffer.close()
            if len(encoded) <= MAX_SCREENSHOT_BYTES:
                break
        if len(encoded) > MAX_SCREENSHOT_BYTES:
            raise ValueError("The window screenshot remains too large after downscaling and compression.")

        width, height = image.size
        return {
            "width": width,
            "height": height,
            "mime_type": "image/jpeg",
            "_jarvis_image_attachment": {
                "mime_type": "image/jpeg",
                "data": base64.b64encode(encoded).decode("ascii"),
                "width": width,
                "height": height,
            },
        }
    finally:
        if image is not source_image:
            close = getattr(image, "close", None)
            if callable(close):
                close()
        close = getattr(source_image, "close", None)
        if callable(close):
            close()
