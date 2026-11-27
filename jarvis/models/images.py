from __future__ import annotations

import re
from typing import Any

from jarvis.models.base import ModelError


MAX_IMAGE_BASE64_CHARS = 5_400_000
MAX_MESSAGE_IMAGE_BASE64_CHARS = 8_000_000
_ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
_BASE64 = re.compile(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?\Z")


def message_images(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate Jarvis's provider-neutral, base64 image attachments."""
    images = message.get("images", [])
    if not isinstance(images, list) or len(images) > 4:
        raise ModelError("A message may contain at most four valid image attachments.")
    if images and message.get("role") != "user":
        raise ModelError("Image attachments are supported only on user messages.")
    result: list[dict[str, Any]] = []
    total_chars = 0
    for image in images:
        if not isinstance(image, dict):
            raise ModelError("Image attachments must be objects.")
        mime_type = image.get("mime_type")
        data = image.get("data")
        if not isinstance(mime_type, str) or mime_type not in _ALLOWED_IMAGE_TYPES:
            raise ModelError("Image attachment MIME type must be JPEG, PNG, WebP, or GIF.")
        if (
            not isinstance(data, str)
            or not data
            or len(data) > MAX_IMAGE_BASE64_CHARS
            or len(data) % 4 != 0
            or not _BASE64.fullmatch(data)
        ):
            raise ModelError("Image attachment must contain bounded, valid base64 data.")
        total_chars += len(data)
        if total_chars > MAX_MESSAGE_IMAGE_BASE64_CHARS:
            raise ModelError("Image attachments on one message exceed Jarvis's size limit.")
        width, height = image.get("width"), image.get("height")
        if width is not None and (type(width) is not int or not 1 <= width <= 16_384):
            raise ModelError("Image width must be an integer between 1 and 16384.")
        if height is not None and (type(height) is not int or not 1 <= height <= 16_384):
            raise ModelError("Image height must be an integer between 1 and 16384.")
        result.append({"mime_type": mime_type, "data": data, "width": width, "height": height})
    return result


def image_token_estimate(images: list[dict[str, Any]]) -> int:
    """Estimate image input conservatively without counting base64 as text tokens."""
    total = 0
    for image in images:
        width, height = image.get("width"), image.get("height")
        if type(width) is int and type(height) is int and width > 0 and height > 0:
            tiles = ((width + 511) // 512) * ((height + 511) // 512)
            total += 85 + tiles * 170
        else:
            total += 2_048
    return total


def image_description(image: dict[str, Any]) -> str:
    width, height = image.get("width"), image.get("height")
    dimensions = f" {width}x{height}" if width and height else ""
    return f"[{image.get('mime_type', 'image')} image{dimensions}]"
