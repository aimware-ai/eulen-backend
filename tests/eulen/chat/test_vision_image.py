"""An image attachment as the model is sent it (§7.7, founder decision 2026-12-15)."""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image

from eulen.chat.attachment_context import VISION_PIXELS, vision_image
from eulen.knowledge.ingestion.render import PageRenderError

_ORIENTATION = 0x0112
_GPS = 0x8825


def _decoded(url: str) -> Image.Image:
    prefix = "data:image/jpeg;base64,"
    assert url.startswith(prefix)
    return Image.open(io.BytesIO(base64.b64decode(url[len(prefix) :])))


def _png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def test_a_small_image_keeps_its_size() -> None:
    assert _decoded(vision_image(_png(400, 300))).size == (400, 300)


def test_a_large_image_is_bounded_to_what_the_model_reads_keeping_its_shape() -> None:
    picture = _decoded(vision_image(_png(4000, 2000)))
    assert picture.width * picture.height <= VISION_PIXELS
    assert abs(picture.width / picture.height - 2.0) < 0.01


def test_a_phone_capture_is_turned_upright_and_loses_its_metadata() -> None:
    exif = Image.Exif()
    exif[_ORIENTATION] = 6
    exif[_GPS] = {1: "N"}
    buffer = io.BytesIO()
    Image.new("RGB", (300, 100), "white").save(buffer, format="JPEG", exif=exif)
    picture = _decoded(vision_image(buffer.getvalue()))
    assert picture.size == (100, 300)
    assert not picture.getexif()


def test_bytes_that_are_not_an_image_are_refused() -> None:
    with pytest.raises(PageRenderError):
        vision_image(b"not an image")
