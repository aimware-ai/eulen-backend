"""An image attachment as the model is sent it (§7.7, founder decision 2026-12-15)."""

from __future__ import annotations

import base64
import io
import uuid

import pytest
from PIL import Image

from eulen.chat import attachment_context
from eulen.chat.attachment_context import VISION_PIXELS, vision_image
from eulen.chat.attachments import IngestStatus
from eulen.knowledge.ingestion.decoders import HEIC_CANARY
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


def test_an_iphone_photograph_is_shown_to_the_model() -> None:
    assert _decoded(vision_image(HEIC_CANARY)).size == (64, 32)


def test_bytes_that_are_not_an_image_are_refused() -> None:
    with pytest.raises(PageRenderError):
        vision_image(b"not an image")


class _Storage:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.reads = 0

    async def get(self, key: str) -> bytes:
        self.reads += 1
        return self.data


def _row(digest: str) -> attachment_context._Row:
    return attachment_context._Row(
        message_id=uuid.uuid4(),
        attachment_id=uuid.uuid4(),
        filename="board.png",
        status=IngestStatus.READY,
        mime="image/png",
        storage_key=f"att/{digest}",
        sha256=digest,
    )


async def test_an_image_is_read_and_decoded_once_per_process() -> None:
    storage = _Storage(_png(64, 48))
    row = _row(uuid.uuid4().hex)

    first = await attachment_context._image(None, storage, row)  # type: ignore[arg-type]
    again = await attachment_context._image(None, storage, row)  # type: ignore[arg-type]

    assert first is not None
    assert first == again
    assert storage.reads == 1


async def test_an_image_that_cannot_be_decoded_goes_as_its_text_alone() -> None:
    storage = _Storage(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    assert await attachment_context._image(None, storage, _row(uuid.uuid4().hex)) is None  # type: ignore[arg-type]


def test_a_turn_reads_no_pixels_where_no_object_storage_is_configured() -> None:
    """A deployment with no bucket still answers about an image, from its text."""
    from config import Environment, load_settings
    from eulen.chat.runtime import vision_storage
    from eulen.data.objects import ObjectStorage

    settings = load_settings(Environment.TEST)
    unconfigured = ObjectStorage(settings.model_copy(update={"object_storage_endpoint": None}))
    configured = ObjectStorage(
        settings.model_copy(
            update={
                "object_storage_endpoint": "https://storage.test",
                "object_storage_access_key_id": "id",
                "object_storage_secret_access_key": "secret",
                "object_storage_bucket": "bucket",
            }
        )
    )

    assert vision_storage(unconfigured) is None
    assert vision_storage(configured) is configured
