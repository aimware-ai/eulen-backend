"""Profile pictures: decoded, re-encoded into fixed sizes, stored and ended (§16.6).

**Nothing a student uploads is ever stored or served as it arrived.** An upload is decoded by
Pillow, restricted to the three raster formats a picture may be (JPEG, PNG and WebP — never SVG,
which is a document that can carry script), and its pixels are drawn into fresh images of three
fixed sizes, encoded as WebP. What reaches storage is therefore only pixels this module wrote:

- **Content, not the name, decides the type.** Pillow identifies the format from the bytes, and
  only the three admitted decoders are offered the file (`Image.open(..., formats=...)`), so a
  file called `photo.jpg` that is anything else is refused, and so is one that is a picture of a
  kind not admitted here.
- **Metadata does not survive.** EXIF (camera, time, GPS position), XMP, comments and embedded
  thumbnails stay in the original, which is discarded: orientation is applied to the pixels
  first, the colour profile is converted to sRGB, and every output is a new image holding nothing
  but its pixels.
- **A polyglot has nothing left to say.** A file that is also an HTML page or a script is
  harmless once only its decoded pixels are kept; the bytes served are this module's own WebP,
  sent as `image/webp` with `nosniff` and a `default-src 'none'` policy (`security.headers`).
- **Bounded before it is decoded, and small straight after.** The size in bytes is capped by the
  route (`picture_max_bytes`); the size in pixels is read from the header and refused above
  `MAX_PICTURE_PIXELS` (a JPEG, decoded at a reduced scale) or `MAX_LOSSLESS_PICTURE_PIXELS` (a PNG
  or WebP, decoded whole) before a single pixel is decoded — the decompression bomb is the file
  whose header admits to what it is; the decoded image is shrunk at once, so one full-size copy is
  the most ever held; and a process decodes at most `CONCURRENT_RENDERS` pictures at a time.

**Fixed sizes: 96, 192 and 384 pixels square**, center-cropped. They cover every avatar size the
client draws (24 to 96 CSS pixels) at one, two and three device pixels per CSS pixel, so a client
always has a size at least as sharp as the screen without the server resizing per request.

**Each picture is a row, and each row names its objects** (`ProfilePicture`, `object_key`): a
replaced picture is a new row with a new id, so an id names the same pixels forever and a client
may cache them for as long as it likes. The old row's objects are deleted after the replacement
commits, so a failure between the two leaves an unreferenced object at worst, never a picture
whose bytes are missing.

**Which picture is shown** (`shown`): the student's own upload, else the picture their identity
provider supplied (fetched once by the `agent` block and re-encoded exactly as an upload is), else
none — and the client draws initials from the name. Removing the upload falls back to the
provider's; removing the provider's records that the student chose not to have it, and no later
sign-in brings it back (`User.provider_picture_removed_at`).

**Who may see a picture is not decided here.** This module stores and reads bytes for an id; the
route that serves them (`agent.router`) admits the picture's owner and the people who share a study
group with them, because study groups are the `agent` block's and this kernel module may not import
it.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import uuid
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError
from sqlalchemy import Select, Text, delete, literal, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import (
    PictureModeration,
    PictureModerationAction,
    PictureSource,
    ProfilePicture,
    User,
)
from eulen.accounts.service import AccountDeparture, Aftermath
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, named_key

logger = logging.getLogger(__name__)

PICTURE_SIZES: Final[tuple[int, ...]] = (96, 192, 384)
"""The square sizes, in pixels, every picture is stored at. See the module docstring."""

MEDIA_TYPE: Final = "image/webp"
"""What every stored picture is, whatever it was uploaded as."""

ACCEPTED_FORMATS: Final[tuple[str, ...]] = ("JPEG", "PNG", "WEBP")
"""The Pillow decoders a picture is offered to, and the only ones. Pillow's names for them."""

ACCEPTED_MEDIA_TYPES: Final[tuple[str, ...]] = ("image/jpeg", "image/png", "image/webp")
"""The same three formats as media types, as a client offers them in a file picker. Published by
`GET /v1/capabilities/pictures` so a client never compiles in its own list."""

MIN_PICTURE_SIDE: Final = 64
"""The shortest side a picture may have, in pixels. Below it, even the smallest stored size
(96 px) would be an enlargement too soft to recognise anyone by."""

MAX_PICTURE_PIXELS: Final = 50_000_000
"""The most pixels a JPEG's header may declare before it is refused undecoded.

Above every current phone's full-resolution photograph (48 megapixels is the largest common
sensor mode), and far below what would let one upload hold the process's memory: a decoded image
costs three or four bytes a pixel, so this bounds one decode near 200 MB, and a JPEG is decoded
at a reduced scale well under that (`render`)."""

MAX_LOSSLESS_PICTURE_PIXELS: Final = 16_000_000
"""The most pixels a PNG or WebP header may declare before it is refused undecoded.

Lower than a JPEG's because neither can be decoded at a reduced scale: the whole image is decoded,
and Pillow's WebP decoder holds it twice. Measured at the limit: about 70 MB for an RGB PNG, 125 MB
for one with transparency and 240 MB for a WebP (and 770 MB for a 50-megapixel PNG of one colour,
160 KB on the wire, before this limit and the shrinking in `render`). Sixteen megapixels is still
several times a phone's screenshot and above any picture a student would save from the web."""

CONCURRENT_RENDERS: Final = 1
"""How many pictures one process decodes at once (`render_async`). Each decode holds up to the
memory measured above, so this, not the number of requests in flight, is what bounds a process's
picture memory; another upload waits its turn — a second or two — which costs a student a moment
rather than costing the process every stream it serves."""

QUALITY: Final = 85
"""WebP quality for every size. Indistinguishable from the source at these sizes, and a 384-pixel
face lands around 20–40 KB."""

_SRGB: Final = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))


class PictureRejection(StrEnum):
    """Why an upload cannot be a picture. Each is one typed refusal (`accounts.errors`)."""

    UNSUPPORTED = "unsupported"
    """Not a JPEG, PNG or WebP image, or one that does not decode."""

    TOO_SMALL = "too_small"
    """Shorter than `MIN_PICTURE_SIDE` on a side."""

    TOO_LARGE = "too_large"
    """More bytes than allowed, or more pixels than `MAX_PICTURE_PIXELS`."""


class PictureRejectedError(ValueError):
    """The bytes cannot be made into a picture, and why."""

    def __init__(self, rejection: PictureRejection, detail: str) -> None:
        super().__init__(detail)
        self.rejection = rejection


def _to_srgb(image: Image.Image, mode: str) -> Image.Image:
    """`image` in `mode`, its colours converted from its embedded profile to sRGB where it has one.

    A phone's photograph is usually tagged Display P3; dropping the tag without converting would
    shift every colour, and browsers assume an untagged image is sRGB. A profile that cannot be
    read or applied is ignored — the picture is still the student's, with its colours as stored.
    """
    profile = image.info.get("icc_profile")
    if isinstance(profile, bytes) and profile:
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(profile))
            converted = ImageCms.profileToProfile(
                image if image.mode in ("RGB", "RGBA", "CMYK", "L") else image.convert(mode),
                source,
                _SRGB,
                outputMode=mode,
            )
            if converted is not None:
                return converted
        except (ImageCms.PyCMSError, OSError, ValueError):
            logger.info("A picture's colour profile could not be applied; kept as stored")
    return image.convert(mode)


_REDUCIBLE_MODES: Final = frozenset({"L", "LA", "RGB", "RGBA", "CMYK", "I", "F"})
"""The modes Pillow's `Image.reduce` accepts."""


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    )


def _upright(image: Image.Image) -> Image.Image:
    """`image` turned the way its EXIF orientation says, or as stored where its EXIF cannot be read.

    A camera or an editor may write a damaged block, and Pillow raises whatever reading it led to.
    The pixels are whole all the same."""
    try:
        return ImageOps.exif_transpose(image)
    except Exception:
        logger.info("A picture's EXIF could not be read; kept as stored")
        return image


def render(data: bytes) -> dict[int, bytes]:
    """Decode `data` and return it re-encoded at each of `PICTURE_SIZES`, keyed by size.

    CPU-bound and synchronous: call it through `render_async`, which runs it off the event loop.
    Raises `PictureRejectedError` for anything that is not an admitted, decodable picture of a
    size this module accepts. See the module docstring for what it guarantees.
    """
    try:
        with Image.open(io.BytesIO(data), formats=ACCEPTED_FORMATS) as image:
            width, height = image.size
            # `MPO` is a JPEG with further pictures after the first, as many phones write them.
            jpeg = image.format in ("JPEG", "MPO")
            limit = MAX_PICTURE_PIXELS if jpeg else MAX_LOSSLESS_PICTURE_PIXELS
            if width * height > limit:
                raise PictureRejectedError(
                    PictureRejection.TOO_LARGE, f"{width}x{height} is more pixels than allowed"
                )
            if min(width, height) < MIN_PICTURE_SIDE:
                raise PictureRejectedError(
                    PictureRejection.TOO_SMALL, f"{width}x{height} is smaller than allowed"
                )
            # A JPEG decodes at a reduced scale where that still leaves at least twice the
            # largest stored size: the decoder skips the detail that would be thrown away anyway,
            # which bounds memory for a large photograph. Other formats ignore the request.
            largest = PICTURE_SIZES[-1] * 2
            image.draft("RGB", (largest, largest))
            # The first frame of an animated picture is the picture.
            image.load()
            # Shrunk straight after decoding, by a whole factor that still leaves at least twice
            # the largest stored size, so every later step (orientation, colour, crop) works on a
            # small copy and only one full-size image is ever held. The copy keeps the EXIF
            # orientation and the colour profile the later steps read.
            factor = min(image.size) // largest
            small: Image.Image = image
            if factor >= 2:
                # `reduce` takes only full-colour and greyscale modes: a palette, 1-bit or 16-bit
                # picture (a screenshot, an exported graphic) is made full-colour first, keeping
                # its transparency.
                whole = (
                    image
                    if image.mode in _REDUCIBLE_MODES
                    else image.convert("RGBA" if _has_alpha(image) else "RGB")
                )
                small = whole.reduce(factor)
                small.info = dict(image.info)
            oriented = _upright(small)
            mode = "RGBA" if _has_alpha(oriented) else "RGB"
            colour = _to_srgb(oriented, mode)
    except PictureRejectedError:
        raise
    except Image.DecompressionBombError as error:
        raise PictureRejectedError(PictureRejection.TOO_LARGE, "a decompression bomb") from error
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError) as error:
        raise PictureRejectedError(PictureRejection.UNSUPPORTED, type(error).__name__) from error

    side = min(colour.size)
    left = (colour.width - side) // 2
    top = (colour.height - side) // 2
    square = colour.crop((left, top, left + side, top + side))

    renditions: dict[int, bytes] = {}
    for size in PICTURE_SIZES:
        resized = square.resize((size, size), Image.Resampling.LANCZOS, reducing_gap=3.0)
        # A new image holds only what is pasted into it: no `info`, no EXIF, no profile.
        clean = Image.new(mode, (size, size))
        clean.paste(resized)
        buffer = io.BytesIO()
        clean.save(buffer, format="WEBP", quality=QUALITY, method=4)
        renditions[size] = buffer.getvalue()
    return renditions


_rendering: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)
"""One semaphore per event loop: a semaphore belongs to the loop it first waited on."""


async def render_async(data: bytes) -> dict[int, bytes]:
    """`render`, on a worker thread, so a large photograph does not stall the event loop, and at
    most `CONCURRENT_RENDERS` at once in this process."""
    loop = asyncio.get_running_loop()
    rendering = _rendering.get(loop)
    if rendering is None:
        rendering = _rendering[loop] = asyncio.Semaphore(CONCURRENT_RENDERS)
    async with rendering:
        return await asyncio.to_thread(render, data)


def object_key(picture_id: uuid.UUID, size: int) -> str:
    """Where one size of one picture is stored: `pic/<picture id>/<size>`."""
    if size not in PICTURE_SIZES:
        raise ValueError(f"{size} is not a picture size")
    return named_key(StoragePrefix.PICTURE, str(picture_id), variant=str(size))


def object_keys(picture_id: uuid.UUID) -> list[str]:
    return [object_key(picture_id, size) for size in PICTURE_SIZES]


def object_keys_query(subject_user_id: uuid.UUID) -> Select[Any]:
    """Every stored object of one account's pictures, as a query — for §25.4's archive manifest,
    which lists object keys from queries so its scope is readable without a database."""
    statements = [
        select(
            literal(f"{StoragePrefix.PICTURE.value}")
            + ProfilePicture.id.cast(Text)
            + literal(f"/{size}")
        ).where(ProfilePicture.user_id == subject_user_id)
        for size in PICTURE_SIZES
    ]
    return select(union_all(*statements).subquery().c[0])


def provider_address_digest(address: str) -> str:
    """The digest an identity provider's picture address is remembered by (`User`)."""
    return hashlib.sha256(address.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------- reading ---


def _preferred(pictures: Sequence[ProfilePicture]) -> ProfilePicture | None:
    by_source = {picture.source: picture for picture in pictures}
    return by_source.get(PictureSource.UPLOAD) or by_source.get(PictureSource.PROVIDER)


async def shown(
    session: AsyncSession, user_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, ProfilePicture]:
    """The picture shown for each of `user_ids` that has one: the upload, else the provider's.

    An account with neither is absent from the result, and the client draws its initials.
    """
    if not user_ids:
        return {}
    found = await session.execute(
        select(ProfilePicture).where(ProfilePicture.user_id.in_(set(user_ids)))
    )
    grouped: dict[uuid.UUID, list[ProfilePicture]] = {}
    for picture in found.scalars().all():
        grouped.setdefault(picture.user_id, []).append(picture)
    return {
        user_id: chosen
        for user_id, pictures in grouped.items()
        if (chosen := _preferred(pictures)) is not None
    }


async def owner_of(session: AsyncSession, picture_id: uuid.UUID) -> uuid.UUID | None:
    """The account a picture belongs to, while it is still that account's, or `None`.

    A picture of a deleted account has no owner a viewer may see: §4.6 hides a deleted account
    from every response."""
    found = await session.execute(
        select(ProfilePicture.user_id)
        .join(User, User.id == ProfilePicture.user_id)
        .where(ProfilePicture.id == picture_id, User.deleted_at.is_(None))
    )
    return found.scalar_one_or_none()


class PictureStorageError(RuntimeError):
    """Picture storage did not answer, or answered with a failure. Nothing was changed."""


STORAGE_FAILURES: Final[tuple[type[Exception], ...]] = (BotoCoreError, ClientError, OSError)
"""What a failing or unreachable bucket raises through `boto3`: a refused connection, a timeout, a
throttled or failed request. Named once, so every guard around storage means the same thing."""


async def read(storage: ObjectStorage, picture_id: uuid.UUID, size: int) -> bytes:
    """One stored size of one picture. Raises `PictureStorageError` if it cannot be read."""
    try:
        return await storage.get(object_key(picture_id, size))
    except STORAGE_FAILURES as error:
        raise PictureStorageError(str(picture_id)) from error


# ---------------------------------------------------------------------------- writing ---


class ProviderPictureSupersededError(RuntimeError):
    """A provider picture arrived for an address the account no longer offers, or after the
    student removed the provider's picture. Nothing is stored."""


class PictureSuspendedError(RuntimeError):
    """An operator has suspended this account's ability to set a picture (`set_suspension`).
    Nothing is stored."""


class PictureOwnerGoneError(RuntimeError):
    """The account was deleted while its picture was on its way. Nothing is stored: the account's
    departure has already removed its pictures, and nothing would ever remove this one."""


async def _locked_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    """The account row, locked for this transaction: two uploads, an upload and a removal, or an
    upload and a provider picture landing at once are applied one after the other."""
    found = await session.execute(
        select(User).where(User.id == user_id).with_for_update(key_share=True)
    )
    return found.scalar_one()


async def _store_objects(
    storage: ObjectStorage, picture_id: uuid.UUID, renditions: Mapping[int, bytes]
) -> None:
    """Put every size; on any failure, delete whatever was put and re-raise."""
    try:
        for size in PICTURE_SIZES:
            await storage.put_named(
                StoragePrefix.PICTURE,
                str(picture_id),
                renditions[size],
                content_type=MEDIA_TYPE,
                variant=str(size),
            )
    except STORAGE_FAILURES as error:
        await _delete_objects(storage, [picture_id])
        raise PictureStorageError(str(picture_id)) from error


async def _delete_objects(storage: ObjectStorage, picture_ids: Sequence[uuid.UUID]) -> None:
    """Delete every size of these pictures. Logged rather than raised: an object left behind is
    unreferenced and unreachable — nothing serves bytes for an id with no row — and is not a
    reason to undo a change the student already saw succeed."""
    keys = [key for picture_id in picture_ids for key in object_keys(picture_id)]
    if not keys:
        return
    try:
        await storage.delete_many(keys)
    except Exception:
        logger.warning(
            "Profile picture objects could not be deleted",
            exc_info=True,
            extra={"picture_object_count": len(keys)},
        )


async def store(
    database: Database,
    storage: ObjectStorage,
    *,
    user_id: uuid.UUID,
    source: PictureSource,
    renditions: Mapping[int, bytes],
    provider_digest: str | None = None,
) -> ProfilePicture:
    """Make `renditions` the account's picture from `source`, replacing any it held from there.

    The objects are written first and the row second, in one transaction under the account's row
    lock, and the replaced picture's objects are deleted only once that has committed. For a
    provider picture, `provider_digest` is the address it was fetched from: if the account has
    since been offered another, or the student removed the provider's picture, nothing is stored
    and `ProviderPictureSupersededError` is raised. If the account was deleted meanwhile, nothing is
    stored and `PictureOwnerGoneError` is raised; if an operator has suspended its pictures,
    `PictureSuspendedError`.
    """
    picture_id = uuid.uuid4()
    await _store_objects(storage, picture_id, renditions)
    replaced: list[uuid.UUID] = []
    try:
        async with database.session() as session:
            user = await _locked_user(session, user_id)
            # Deletion takes this same lock, so after it the departure has run or will see this row.
            if user.deleted_at is not None:
                raise PictureOwnerGoneError
            # A suspension takes this lock too: a picture already on its way when it lands is
            # refused here, not stored after it.
            if user.picture_suspended_at is not None:
                raise PictureSuspendedError
            if source is PictureSource.PROVIDER and (
                user.provider_picture_removed_at is not None
                or user.provider_picture_digest != provider_digest
            ):
                raise ProviderPictureSupersededError
            previous = await session.execute(
                select(ProfilePicture).where(
                    ProfilePicture.user_id == user_id, ProfilePicture.source == source
                )
            )
            for old in previous.scalars().all():
                replaced.append(old.id)
                await session.delete(old)
            await session.flush()
            picture = ProfilePicture(id=picture_id, user_id=user_id, source=source)
            session.add(picture)
            await session.flush()
            session.expunge(picture)
    except BaseException:
        await _delete_objects(storage, [picture_id])
        raise
    await _delete_objects(storage, replaced)
    return picture


async def remove(
    database: Database, storage: ObjectStorage, *, user_id: uuid.UUID, at: datetime
) -> ProfilePicture | None:
    """Remove the picture that is shown, and return the one shown now, if any.

    The upload where there is one, which leaves the provider's picture showing if the account has
    it. Otherwise the provider's, recording that the student chose not to have it so that no later
    sign-in brings it back. With neither, nothing changes: removing nothing is the same request
    repeated, not an error.
    """
    removed: list[uuid.UUID] = []
    async with database.session() as session:
        user = await _locked_user(session, user_id)
        found = await session.execute(
            select(ProfilePicture).where(ProfilePicture.user_id == user_id)
        )
        pictures = {picture.source: picture for picture in found.scalars().all()}
        upload = pictures.pop(PictureSource.UPLOAD, None)
        if upload is not None:
            removed.append(upload.id)
            await session.delete(upload)
        else:
            provider = pictures.pop(PictureSource.PROVIDER, None)
            if provider is not None:
                removed.append(provider.id)
                await session.delete(provider)
                user.provider_picture_removed_at = at
        await session.flush()
        remaining = _preferred(list(pictures.values()))
        if remaining is not None:
            session.expunge(remaining)
    await _delete_objects(storage, removed)
    return remaining


# --------------------------------------------------------------- the provider's picture ---


ProviderPictureIngest = Callable[[uuid.UUID, str], Awaitable[None]]
"""What fetches an identity provider's picture for an account: given the account and the address,
it arranges for the picture to be fetched, re-encoded and stored (`agent.pictures`). It must return
promptly — it is called on a student's request — and may raise if it could not arrange it."""

_ingest: ProviderPictureIngest | None = None


def register_provider_picture_ingest(ingest: ProviderPictureIngest | None) -> None:
    """Make `ingest` the process's way to fetch a provider's picture. `None` unregisters it.

    A registration rather than an import, for the reason `service.register_departure` is one: the
    fetch goes through the SSRF guard and fetcher of a block above this kernel module, so the
    application's composition root (`eulen/main.py`) hands it down."""
    global _ingest
    _ingest = ingest


async def offer_provider_picture(database: Database, user: User, address: str) -> User:
    """Fetch the identity provider's picture for `user` if this address is new to the account.

    Called with every verified identity that names a picture (`accounts.dependencies`), so it does
    nothing at all in the ordinary case: the address is the one already taken, or the student
    removed the provider's picture. Otherwise the address is recorded **first** and the fetch
    arranged **second**, so the fetch always finds the address it was arranged for; a fetch that
    could not be arranged puts the previous address back (unless another request has recorded a
    newer one since), so it is tried again on the next request rather than forgotten. Two requests
    racing here arrange it twice, which the fetch's own deduplication by account and address
    absorbs. Only the two picture columns are written, never the rest of a row this request read
    earlier. The picture itself arrives later, never on this request: a third party's server is no
    reason for a student's request to wait.
    """
    digest = provider_address_digest(address)
    if (
        user.provider_picture_removed_at is not None
        or user.picture_suspended_at is not None
        or user.provider_picture_digest == digest
    ):
        return user
    if _ingest is None:
        return user
    async with database.session() as session:
        found = await session.execute(
            update(User)
            .where(
                User.id == user.id,
                User.deleted_at.is_(None),
                User.provider_picture_removed_at.is_(None),
                User.picture_suspended_at.is_(None),
                User.provider_picture_digest.is_distinct_from(digest),
            )
            .values(provider_picture_digest=digest)
            .returning(User.provider_picture_digest)
        )
        recorded = found.first() is not None
    if not recorded:
        return user
    previous = user.provider_picture_digest
    try:
        await _ingest(user.id, address)
    except Exception:
        logger.warning("The provider's picture could not be queued for fetching", exc_info=True)
        async with database.session() as session:
            await session.execute(
                update(User)
                .where(User.id == user.id, User.provider_picture_digest == digest)
                .values(provider_picture_digest=previous)
            )
        return user
    user.provider_picture_digest = digest
    return user


# ----------------------------------------------------------------------- moderation ---


class PictureAccountNotFoundError(LookupError):
    """No live account has this id: none was ever created, or it was deleted."""


@dataclass(frozen=True, slots=True)
class Moderated:
    """What an operator's act did. `changed` is false for an act that found nothing to do, which
    records nothing (the first act's record stands)."""

    changed: bool
    removed: tuple[uuid.UUID, ...]
    """The ids of the pictures removed, each now answered `not_found`."""

    suspended_at: datetime | None
    """The account's suspension as it now stands."""


async def _live_locked_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    found = await session.execute(
        select(User)
        .where(User.id == user_id, User.deleted_at.is_(None))
        .with_for_update(key_share=True)
    )
    user = found.scalar_one_or_none()
    if user is None:
        raise PictureAccountNotFoundError(str(user_id))
    return user


def _record(
    session: AsyncSession,
    user_id: uuid.UUID,
    action: PictureModerationAction,
    operator: str,
    evidence: str,
) -> None:
    session.add(
        PictureModeration(
            user_id=user_id, action=action, operator=operator.strip(), evidence=evidence.strip()
        )
    )


def _attributed(operator: str, evidence: str) -> None:
    if not operator.strip() or not evidence.strip():
        raise ValueError("an operator act names the operator and the evidence they relied on")


async def remove_by_operator(
    database: Database,
    storage: ObjectStorage,
    *,
    user_id: uuid.UUID,
    operator: str,
    evidence: str,
) -> Moderated:
    """Remove every picture an account holds — its upload and its provider's — so it shows
    initials, and record who did it and why.

    Under the account's row lock, like every picture write: an upload or a provider picture
    landing at the same moment is applied before or after, never half. The provider's address is
    kept, so that same picture is not fetched again at the next sign-in; a new address the provider
    offers later is fetched unless the account is suspended (`set_suspension`). Removing from an
    account with no picture changes and records nothing. Objects are deleted once the removal has
    committed."""
    _attributed(operator, evidence)
    async with database.session() as session:
        user = await _live_locked_user(session, user_id)
        found = await session.execute(
            delete(ProfilePicture)
            .where(ProfilePicture.user_id == user_id)
            .returning(ProfilePicture.id)
        )
        removed = tuple(found.scalars().all())
        if removed:
            _record(session, user_id, PictureModerationAction.REMOVED, operator, evidence)
        suspended_at = user.picture_suspended_at
    await _delete_objects(storage, list(removed))
    if removed:
        logger.info(
            "An operator removed an account's pictures",
            extra={
                "user_id": str(user_id),
                "operator": operator.strip(),
                "picture_count": len(removed),
            },
        )
    return Moderated(changed=bool(removed), removed=removed, suspended_at=suspended_at)


async def set_suspension(
    database: Database,
    *,
    user_id: uuid.UUID,
    suspended: bool,
    operator: str,
    evidence: str,
    at: datetime,
) -> Moderated:
    """Suspend, or restore, an account's ability to set a picture, and record who did it and why.

    Suspending refuses uploads (`picture_suspended`) and stops the provider's picture from being
    fetched or stored; it does not itself remove the picture shown, which `remove_by_operator`
    does. Restoring lifts only the suspension. Repeating either changes and records nothing."""
    _attributed(operator, evidence)
    async with database.session() as session:
        user = await _live_locked_user(session, user_id)
        changed = (user.picture_suspended_at is None) == suspended
        if changed:
            user.picture_suspended_at = at if suspended else None
            _record(
                session,
                user_id,
                PictureModerationAction.SUSPENDED
                if suspended
                else PictureModerationAction.RESTORED,
                operator,
                evidence,
            )
        suspended_at = user.picture_suspended_at
    if changed:
        logger.info(
            "An operator changed whether an account may set a picture",
            extra={
                "user_id": str(user_id),
                "operator": operator.strip(),
                "picture_suspended": suspended,
            },
        )
    return Moderated(changed=changed, removed=(), suspended_at=suspended_at)


@dataclass(frozen=True, slots=True)
class ModerationState:
    """An account's pictures as an operator reads them: what is held, whether it is suspended,
    and every act on them, newest first."""

    pictures: tuple[ProfilePicture, ...]
    suspended_at: datetime | None
    history: tuple[PictureModeration, ...]


async def moderation_state(database: Database, user_id: uuid.UUID) -> ModerationState:
    """What `ModerationState` describes, for a live account; `PictureAccountNotFoundError`
    otherwise."""
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None or user.deleted_at is not None:
            raise PictureAccountNotFoundError(str(user_id))
        held = await session.execute(
            select(ProfilePicture).where(ProfilePicture.user_id == user_id)
        )
        acts = await session.execute(
            select(PictureModeration)
            .where(PictureModeration.user_id == user_id)
            .order_by(PictureModeration.created_at.desc(), PictureModeration.id)
        )
        state = ModerationState(
            pictures=tuple(held.scalars().all()),
            suspended_at=user.picture_suspended_at,
            history=tuple(acts.scalars().all()),
        )
        session.expunge_all()
    return state


# ----------------------------------------------------------------- account deletion ---


def departure(storage: ObjectStorage) -> AccountDeparture:
    """Delete an account's pictures with the account (§4.6's exception for pictures, §16.6).

    A deleted account is hidden from every response, so its pictures would never be shown again;
    keeping them would keep a photograph of a person who asked to leave. The rows go in the
    deletion's own transaction, and the objects after it commits; so do the operators' record of
    what they did to them (`picture_moderations`) and any suspension.
    """

    async def leave(session: AsyncSession, user_id: uuid.UUID, at: datetime) -> Aftermath:
        del at
        found = await session.execute(
            delete(ProfilePicture)
            .where(ProfilePicture.user_id == user_id)
            .returning(ProfilePicture.id)
        )
        gone = list(found.scalars().all())
        # The operators' record and any suspension go with the pictures they were about.
        await session.execute(delete(PictureModeration).where(PictureModeration.user_id == user_id))
        await session.execute(
            update(User).where(User.id == user_id).values(picture_suspended_at=None)
        )

        async def aftermath() -> None:
            if storage.is_configured():
                await _delete_objects(storage, gone)

        return aftermath

    return leave
