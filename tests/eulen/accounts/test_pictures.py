"""Profile pictures, decoded and re-encoded (§16.6): what a picture may be, and what survives.

The security properties are the assertions, each against real bytes through the real decoder:

- **Content decides the type.** An SVG, a GIF, a HEIC, random bytes and a renamed text file are
  refused whatever they claim to be; only JPEG, PNG and WebP are offered to a decoder at all.
- **Nothing of the original survives.** EXIF — the camera, the time and a GPS position — XMP, a
  comment and the colour profile are absent from every output; orientation is applied to the
  pixels; a polyglot's trailing payload is gone; every output is a fresh WebP.
- **Bounds hold before decoding.** A header declaring more pixels than allowed is refused without
  being decoded, and so is one too small to show.
- **Fixed sizes.** Every picture becomes the same three squares.
"""

from __future__ import annotations

import io
import struct
import uuid
import zlib

import pytest
from PIL import Image, ImageCms
from starlette.requests import Request
from starlette.types import Message

from eulen.accounts import pictures
from eulen.accounts.identity import provider_name, provider_picture
from eulen.accounts.pictures import PictureRejectedError, PictureRejection, render
from eulen.accounts.router import _body_within


def _encoded(image: Image.Image, image_format: str, **options: object) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=image_format, **options)
    return buffer.getvalue()


def _opened(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def _rejection(data: bytes) -> PictureRejection:
    with pytest.raises(PictureRejectedError) as raised:
        render(data)
    return raised.value.rejection


# ---------------------------------------------------------------------- what is taken ---


@pytest.mark.parametrize("image_format", ["JPEG", "PNG", "WEBP"])
def test_each_accepted_format_becomes_three_webp_squares(image_format: str) -> None:
    source = Image.new("RGB", (900, 600), (40, 90, 200))

    renditions = render(_encoded(source, image_format))

    assert sorted(renditions) == [96, 192, 384]
    for size, data in renditions.items():
        image = _opened(data)
        assert image.format == "WEBP"
        assert image.size == (size, size)


def test_a_wide_picture_is_cropped_to_its_centre() -> None:
    """Left third red, centre blue, right third green: the square is the blue middle."""
    source = Image.new("RGB", (900, 300), (255, 0, 0))
    source.paste((0, 0, 255), (300, 0, 600, 300))
    source.paste((0, 255, 0), (600, 0, 900, 300))

    largest = _opened(render(_encoded(source, "PNG"))[384]).convert("RGB")

    for point in [(5, 5), (192, 192), (378, 378)]:
        red, green, blue = largest.getpixel(point)  # type: ignore[misc]
        assert blue > 200 and red < 40 and green < 40


def test_transparency_is_kept() -> None:
    source = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    source.paste((255, 255, 255, 255), (50, 50, 150, 150))

    image = _opened(render(_encoded(source, "PNG"))[96])

    assert image.mode == "RGBA"
    assert image.getpixel((2, 2))[3] == 0  # type: ignore[index]


def test_an_animated_picture_keeps_its_first_frame_only() -> None:
    frames = [Image.new("RGB", (200, 200), colour) for colour in ((255, 0, 0), (0, 255, 0))]
    animated = _encoded(frames[0], "WEBP", save_all=True, append_images=frames[1:], duration=100)

    image = _opened(render(animated)[96]).convert("RGB")

    assert getattr(image, "n_frames", 1) == 1
    red, green, _ = image.getpixel((48, 48))  # type: ignore[misc]
    assert red > 200 and green < 40


# ----------------------------------------------------------- nothing of the original ---


def test_exif_gps_and_camera_details_do_not_survive_and_orientation_is_applied() -> None:
    """A photograph tagged "rotate 90°", with a camera, a time and a GPS position in its EXIF:
    the output is upright and carries none of it."""
    source = Image.new("RGB", (400, 200), (10, 10, 10))
    source.paste((250, 250, 250), (0, 0, 200, 200))  # the left half is light
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90° clockwise to display.
    exif[0x010F] = "PhoneMaker"
    exif[0x0132] = "2026:12:03 10:00:00"
    exif[0x8825] = {1: "N", 2: (31.0, 57.0, 0.0), 3: "E", 4: (35.0, 55.0, 0.0)}
    jpeg = _encoded(source, "JPEG", exif=exif.tobytes(), comment=b"private note")

    for data in render(jpeg).values():
        image = _opened(data)
        assert not image.getexif()
        assert "exif" not in image.info
        assert "xmp" not in image.info
        assert "icc_profile" not in image.info
        assert b"PhoneMaker" not in data
        assert b"private note" not in data
    # Rotated 90° clockwise, the light left half is on top.
    upright = _opened(render(jpeg)[96]).convert("L")
    assert upright.getpixel((48, 4)) > 200  # type: ignore[operator]
    assert upright.getpixel((48, 92)) < 60  # type: ignore[operator]


def test_a_colour_profile_is_applied_and_not_carried() -> None:
    """The profile goes through the colour conversion and is then dropped: the output is untagged
    sRGB, the colour a browser assumes for an untagged image."""
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    source = Image.new("RGB", (200, 200), (120, 60, 30))

    data = render(_encoded(source, "PNG", icc_profile=srgb))[96]

    image = _opened(data)
    assert "icc_profile" not in image.info
    red, green, blue = image.convert("RGB").getpixel((40, 40))  # type: ignore[misc]
    assert abs(red - 120) < 6 and abs(green - 60) < 6 and abs(blue - 30) < 6


def test_a_polyglot_keeps_only_its_pixels() -> None:
    """A JPEG that is also an HTML page with a script after its end marker: the output is this
    module's own WebP, and the payload is nowhere in it."""
    payload = b"<html><script>alert(document.cookie)</script></html>"
    polyglot = _encoded(Image.new("RGB", (200, 200), (1, 2, 3)), "JPEG") + payload

    for data in render(polyglot).values():
        assert payload not in data
        assert b"<script" not in data
        assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"


# ------------------------------------------------------------------ what is refused ---


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect/></svg>', id="svg"
        ),
        pytest.param(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n", id="pdf"),
        pytest.param(b"just some text pretending to be photo.jpg", id="text"),
        pytest.param(b"", id="empty"),
        pytest.param(bytes(range(256)) * 40, id="noise"),
        pytest.param(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64, id="heic"),
    ],
)
def test_what_is_not_a_picture_is_refused(data: bytes) -> None:
    assert _rejection(data) is PictureRejection.UNSUPPORTED


@pytest.mark.parametrize("image_format", ["GIF", "BMP", "TIFF", "ICO"])
def test_a_real_image_in_a_format_not_taken_is_refused(image_format: str) -> None:
    """Content decides: a well-formed GIF is still not one of the three."""
    assert (
        _rejection(_encoded(Image.new("RGB", (128, 128), (5, 5, 5)), image_format))
        is PictureRejection.UNSUPPORTED
    )


def test_a_truncated_picture_is_refused() -> None:
    whole = _encoded(Image.new("RGB", (400, 400), (90, 90, 90)), "PNG", compress_level=0)

    assert _rejection(whole[: len(whole) // 2]) is PictureRejection.UNSUPPORTED


def test_a_picture_too_small_to_show_is_refused() -> None:
    side = pictures.MIN_PICTURE_SIDE - 1

    assert _rejection(_encoded(Image.new("RGB", (400, side)), "PNG")) is PictureRejection.TOO_SMALL


def _png_declaring(width: int, height: int) -> bytes:
    """A PNG whose header declares `width`×`height` and whose data is one compressed row — what a
    decompression bomb looks like before anyone decodes it."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00" * (width * 3 + 1)))
        + chunk(b"IEND", b"")
    )


def test_a_header_declaring_too_many_pixels_is_refused_without_decoding() -> None:
    bomb = _png_declaring(20_000, 20_000)

    assert len(bomb) < 100_000
    assert _rejection(bomb) is PictureRejection.TOO_LARGE


async def test_a_declared_length_that_is_no_number_is_counted_as_it_arrives() -> None:
    """`²` is a digit to `str.isdigit` and nothing `int` can read."""

    async def receive() -> Message:
        return {"type": "http.request", "body": b"picture"}

    request = Request({"type": "http", "headers": [(b"content-length", b"\xb2")]}, receive)

    assert await _body_within(request, limit=7) == b"picture"


# -------------------------------------------------------------------------- the keys ---


def test_every_size_has_its_own_key_under_the_picture() -> None:
    picture_id = uuid.UUID("0b8f7d1e-4b1a-4c39-9a51-6d1f6f6f0a01")

    assert pictures.object_keys(picture_id) == [
        f"pic/{picture_id}/96",
        f"pic/{picture_id}/192",
        f"pic/{picture_id}/384",
    ]
    with pytest.raises(ValueError, match="not a picture size"):
        pictures.object_key(picture_id, 100)


# ---------------------------------------------------------- what a token may name ---


def test_the_provider_picture_is_taken_from_user_metadata_over_https_only() -> None:
    assert (
        provider_picture({"avatar_url": "https://lh3.googleusercontent.com/a/x=s96-c"})
        == "https://lh3.googleusercontent.com/a/x=s96-c"
    )
    assert provider_picture({"picture": "https://pbs.twimg.com/p.jpg"}) == (
        "https://pbs.twimg.com/p.jpg"
    )
    assert provider_picture({"avatar_url": "http://lh3.googleusercontent.com/a/x"}) is None
    assert provider_picture({"avatar_url": "javascript:alert(1)"}) is None
    assert provider_picture({"avatar_url": "https://x/" + "a" * 3000}) is None
    assert provider_picture({"avatar_url": 42}) is None
    assert provider_picture(None) is None


def test_the_provider_name_is_trimmed_and_bounded() -> None:
    assert provider_name({"full_name": "  Lina   Farah "}) == "Lina Farah"
    assert provider_name({"name": "نورة الخليل"}) == "نورة الخليل"
    assert provider_name({"full_name": "   "}) is None
    assert provider_name({"full_name": "x" * 201}) is None
    assert provider_name({"full_name": "Lina\u0000Farah"}) is None
    assert provider_name(None) is None
    # A zero-width non-joiner and a right-to-left mark: invisible, and part of how it is written.
    assert provider_name({"name": "علی\u200cرضا\u200f"}) == "علی\u200cرضا\u200f"
    assert provider_name({"name": "\u200f\u200c"}) is None


def test_a_lossless_picture_is_held_to_its_own_lower_pixel_limit() -> None:
    """A PNG or WebP is decoded whole, so it may declare fewer pixels than a JPEG, which is decoded
    at a reduced scale; the header alone decides, before anything is decoded."""
    side = int(pictures.MAX_LOSSLESS_PICTURE_PIXELS**0.5) + 1

    assert _rejection(_png_declaring(side, side)) is PictureRejection.TOO_LARGE
    assert side * side < pictures.MAX_PICTURE_PIXELS


def test_a_photograph_with_a_second_picture_in_it_is_held_to_a_jpeg_s_limit() -> None:
    """Many phones write a second picture, a gain or depth map, after the photograph. Pillow calls
    the file `MPO`; its first picture is a JPEG, decoded at a reduced scale like any other."""
    side = int(pictures.MAX_LOSSLESS_PICTURE_PIXELS**0.5) + 1
    photograph = _encoded(
        Image.new("RGB", (side, side), (40, 90, 200)),
        "MPO",
        save_all=True,
        append_images=[Image.new("RGB", (64, 64))],
    )

    assert Image.open(io.BytesIO(photograph)).format == "MPO"
    assert sorted(render(photograph)) == [96, 192, 384]


@pytest.mark.parametrize("exif", [b"Exif\x00\x00MM\x00*", b"Exif\x00\x00neither byte order"])
def test_a_picture_whose_exif_is_damaged_is_kept_as_stored(exif: bytes) -> None:
    """What cannot be read says nothing about the pixels, which are whole."""
    data = _encoded(Image.new("RGB", (200, 200), (120, 60, 30)), "PNG", exif=exif)

    assert _opened(render(data)[96]).size == (96, 96)


def test_orientation_and_colour_survive_the_shrink_after_decoding() -> None:
    """A picture large enough to be shrunk straight after decoding is still turned upright by its
    EXIF orientation: the shrunk copy keeps what the later steps read."""
    source = Image.new("RGB", (3200, 1600), (10, 10, 10))
    source.paste((250, 250, 250), (0, 0, 1600, 1600))  # the left half is light
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90° clockwise to display.

    upright = _opened(render(_encoded(source, "PNG", exif=exif.tobytes()))[96]).convert("L")

    assert upright.getpixel((48, 4)) > 200  # type: ignore[operator]
    assert upright.getpixel((48, 92)) < 60  # type: ignore[operator]


@pytest.mark.parametrize(
    ("mode", "options", "stored_mode"),
    [
        ("P", {}, "RGB"),
        ("P", {"transparency": 0}, "RGBA"),
        ("1", {}, "RGB"),
        ("I;16", {}, "RGB"),
    ],
)
def test_a_large_palette_or_deep_png_is_taken_like_any_other(
    mode: str, options: dict[str, object], stored_mode: str
) -> None:
    """Screenshots and exported graphics are often palette or 16-bit PNGs; one large enough to be
    shrunk straight after decoding is made full-colour first, keeping its transparency."""
    side = pictures.PICTURE_SIZES[-1] * 4  # past where a decoded picture is shrunk

    renditions = render(_encoded(Image.new(mode, (side, side)), "PNG", **options))

    assert set(renditions) == set(pictures.PICTURE_SIZES)
    assert _opened(renditions[96]).mode == stored_mode
