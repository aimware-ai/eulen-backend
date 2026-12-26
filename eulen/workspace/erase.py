"""Erase Library items for good: the operator's act, never a student's route (§4.6, §16.1).

    python -m eulen.workspace.erase --operator NAME --reason TEXT --item ID [--item ID ...]
    python -m eulen.workspace.erase --operator NAME --reason TEXT --digest SHA256

**Why this is not an API route.** User content is retained indefinitely (`AIMWARE_CONCEPT.md`
§4.17) and a student's delete is a removal that hides and keeps (`library.remove_item`): the
document, its chunks and vectors, its page renders and the stored bytes stay, so an identical
re-upload restores the same rows for nothing (§16.1). What still needs a genuine delete is a
*legitimate deletion* — a copyright takedown, unlawful content, a verified request the founders
have agreed to honour — and every one of those is decided by a person, not by a button. So the
destructive act is reachable only by someone holding the production credentials, and each run
records who did it and why.

**By item, or by content.** `--item` erases the named Library items whoever owns them. `--digest`
erases every Library item, across every account, that holds the uploaded file with that SHA-256:
the shape a takedown has, because a content-addressed upload (`att/<sha256>`) is one object shared
by everyone who uploaded the same bytes.

**What goes, and what stays.** Each item is erased by `library.erase_item` in its own transaction:
the item, its document, chunks, vectors, page addresses, OCR checkpoint and bibliographic record go;
a Writer citation keeps its quotation with its pointer nulled. Objects are deleted once the
transaction that released them has committed, and only when no row names them any more — a file
someone also sent in a chat (`attachments`) is still named, and is reported as kept rather than
deleted out from under a conversation (§7.4 keeps messages and their attachments).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select

from config import get_settings
from eulen.accounts.errors import ApiError, ErrorCode
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, content_addressed_key
from eulen.knowledge import lifecycle
from eulen.observability import configure_observability
from eulen.workspace import library
from eulen.workspace.models import LibraryItem

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Erasure:
    """What one run did, for the operator and for the audit log."""

    erased: tuple[uuid.UUID, ...]
    """The Library items that no longer exist."""

    not_found: tuple[uuid.UUID, ...]
    """Ids named with `--item` that matched no Library item — nothing was done for them."""

    objects_deleted: tuple[str, ...]
    """Stored objects removed from the bucket because no row names them any more."""

    objects_kept: tuple[str, ...]
    """The content `--digest` named, still stored because another row — a chat attachment — names
    it. The Library no longer holds it; the conversation that carried the file still does."""

    objects_waiting: tuple[str, ...]
    """Page renders written in the last fortnight. Someone may be reading in the same page, so the
    daily sweep deletes them once that has passed (`lifecycle.wanted_until`)."""

    objects_failed: tuple[str, ...]
    """Objects nothing names any more whose delete the store refused. Their rows are gone; the
    bytes must be removed by hand, and the run exits non-zero until they are."""

    @property
    def complete(self) -> bool:
        return not self.not_found and not self.objects_failed


async def _targets(
    database: Database, *, item_ids: Sequence[uuid.UUID], key: str | None
) -> tuple[tuple[tuple[uuid.UUID, uuid.UUID], ...], tuple[uuid.UUID, ...]]:
    """`(item, owner)` for every item this run erases, and the named ids that matched nothing.

    Read without the owner predicate every student-facing path applies, which is the point of
    the operator's act; `library.erase_item` then takes each item's own lock under its owner.
    """
    statement = select(LibraryItem.id, LibraryItem.user_id)
    statement = (
        statement.where(LibraryItem.storage_key == key)
        if key is not None
        else statement.where(LibraryItem.id.in_(tuple(item_ids)))
    )
    async with database.session() as session:
        rows = (await session.execute(statement.order_by(LibraryItem.id))).all()
    found = tuple((row.id, row.user_id) for row in rows)
    present = {item_id for item_id, _ in found}
    missing = tuple(dict.fromkeys(item_id for item_id in item_ids if item_id not in present))
    return found, missing


async def erase(
    database: Database,
    storage: ObjectStorage,
    *,
    operator: str,
    reason: str,
    item_ids: Sequence[uuid.UUID] = (),
    digest: str | None = None,
) -> Erasure:
    """Erase the named Library items and the stored objects they alone named (§4.6, §16.1).

    Exactly one of `item_ids` and `digest` names the work. Every item is its own transaction,
    followed by its own objects, so an item that fails leaves the ones before it erased, bytes
    and all, and is reported by the exception rather than half-done; a re-run finds the erased
    ones gone and carries on with the rest.
    """
    if not operator.strip() or not reason.strip():
        raise ValueError("an erasure records who asked for it and why; both are required")
    if (digest is None) == (not item_ids):
        raise ValueError("name the items to erase, or the content, but not both")
    key = content_addressed_key(StoragePrefix.ATTACHMENT, digest) if digest is not None else None

    targets, missing = await _targets(database, item_ids=item_ids, key=key)
    vanished: list[uuid.UUID] = []
    erased: list[uuid.UUID] = []
    deleted: list[str] = []
    waiting: list[str] = []
    failed: list[str] = []
    for item_id, owner in targets:
        try:
            async with database.session() as session:
                orphaned = await library.erase_item(session, owner, item_id)
        except ApiError as error:
            # Gone between the read above and its own lock — erased by a run that overlapped
            # this one. Nothing is left to do for it, and the rest still runs.
            if error.code is not ErrorCode.NOT_FOUND:
                raise
            vanished.append(item_id)
            continue
        erased.append(item_id)
        logger.info(
            "Library item erased",
            extra={
                "library_item_id": str(item_id),
                "owner_user_id": str(owner),
                "operator": operator,
                "erasure_reason": reason,
            },
        )
        # After the commit, because a bucket delete cannot be rolled back with a transaction that
        # then fails; before the next item, because no row leads back to these if the run stops.
        for orphan in orphaned:
            try:
                if await lifecycle.wanted_until(storage, orphan) is not None:
                    waiting.append(orphan)
                    continue
                await storage.delete(orphan)
            except Exception:
                logger.error("An erased item's stored object could not be deleted", exc_info=True)
                failed.append(orphan)
            else:
                deleted.append(orphan)

    kept = (key,) if key is not None and erased and key not in (*deleted, *failed) else ()
    return Erasure(
        erased=tuple(erased),
        not_found=(*missing, *vanished),
        objects_deleted=tuple(deleted),
        objects_kept=kept,
        objects_waiting=tuple(waiting),
        objects_failed=tuple(failed),
    )


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m eulen.workspace.erase",
        description="Erase Library items for good, for a legitimate deletion request.",
    )
    parser.add_argument("--operator", required=True, help="who is running this erasure")
    parser.add_argument("--reason", required=True, help="why: the request or ticket it answers")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--item", dest="items", action="append", type=uuid.UUID, help="a Library item id"
    )
    target.add_argument("--digest", help="the SHA-256 of an uploaded file, lowercase hex")
    return parser.parse_args(argv)


async def run(arguments: argparse.Namespace) -> Erasure:
    settings = get_settings()
    storage = ObjectStorage(settings)
    if not storage.is_configured():
        raise SystemExit("Object storage is not configured; erasing would leave the bytes behind.")
    database = Database(settings)
    try:
        return await erase(
            database,
            storage,
            operator=arguments.operator,
            reason=arguments.reason,
            item_ids=tuple(arguments.items or ()),
            digest=arguments.digest,
        )
    finally:
        await database.dispose()


def main(argv: Sequence[str] | None = None) -> None:
    # The process's own JSON logging, so what the run reports — every field — is printed.
    configure_observability(get_settings())
    arguments = _arguments(argv)
    try:
        result = asyncio.run(run(arguments))
    except ValueError as error:
        raise SystemExit(str(error)) from error
    logger.info(
        "Erasure finished",
        extra={
            "operator": arguments.operator,
            "erasure_reason": arguments.reason,
            "items_erased": len(result.erased),
            "items_not_found": [str(item_id) for item_id in result.not_found],
            "objects_deleted": len(result.objects_deleted),
            "objects_kept": list(result.objects_kept),
            "objects_waiting": len(result.objects_waiting),
            "objects_failed": list(result.objects_failed),
        },
    )
    sys.exit(0 if result.complete else 1)


if __name__ == "__main__":
    main()
