"""§25.4's platform-side full-account export — internal-only, audited, short-lived
(§32.69).

**This is not a data-portability feature and is not shaped like one.** Its purpose is
platform analysis: investigating a quality complaint end to end, reconstructing what a
turn actually saw, building an evaluation set from real usage, an abuse investigation.
There is no user-facing surface, no `/v1` route, and no student token that reaches it
(§25.4). `EULEN_UX_BLUEPRINT.md` §9.9's user-facing half is per-artifact export (§16.4),
which is a different capability that already exists.

**What the archive holds: everything the account's own record touches, and nothing else.** §25.4
says "a **full** per-account dataset", and the archive is only worth its access controls if a whole
record means a whole record: the tables that existed when that sentence was written, and every one a
later phase added — the account's identities and its plan, its threads and messages **including
soft-deleted rows**, `turn_requests` — every submission the account made, including those withdrawn
or refused before they became messages (§7.9) — the work records of its private threads (§8.6.1),
its generations, citations and **retrieval events**
(what a turn actually asked for and what it was allowed to see), its uploads and their ingestion
state, its memories **including superseded rows**, its Library and the documents and passages behind
it, its imported references and its reference-manager connections, its Writer documents with
revisions, citations and **assistant edit requests**, its card sets, cards and **reviews**, its
exports, its scheduled tasks and runs, its Deep Research runs and Council sessions with their
takes and activity trails, its skills and their publication state, its credit ledger with every
`ledger_lines` row that priced it,
its notifications and notification preferences, the announcements it closed, its daily activity and
recaps, the audit rows of its own exports, the student lists it downloaded as an institution's
admin and the designations that made it one or ended that, and its part in every study group
(§16.5) — the groups it owns or was ever in, its own memberships, the invites it issued or
redeemed, the reports it filed or was the subject of, and the group history entries it took part
in — plus a **manifest of object-storage keys rather than the
objects themselves**. The archive references a 200 MB lecture recording; it does not contain one.

**Four blocks hand their own rows in** (D6(a), `EULEN_MODULAR_MONOLITH.md` §4.3). `agent`,
`workspace`, `billing` and `retention` sit beside `analytics` in the layer contract, so this module
may not read their tables; each contributes its tables — and `workspace` the storage keys its rows
point at — through `AccountRows`, filled by the worker (`eulen.worker.ACCOUNT_ROWS`). The order of
the archive, the scoping rules every query follows, the serialisation and the redaction stay here:
`extracts` places each contributed table where it always stood, and a contribution that is missing,
doubled or names a table this list does not place is refused as a composition defect.

**The list is a decision, not a remainder.** `extracts` and `OUT_OF_SCOPE` must between them name
every table the schema has, and a test fails if they do not — the same rule `row_of` applies to a
table's columns, one level up. A hand-kept list of tables is a list that silently omits the next
one a phase adds, and the omission is invisible until an investigation needs exactly the thing
that is missing; what makes it safe to leave a table out is having written down why.

**Five controls, because this is a bulk-PII operation** (§25.4). Four of them are here:

1. **The audit row is written before the export runs**, so an abandoned export still
   leaves a trace. That ordering is `AccountExport`'s reason for existing, and it is why
   `assemble` takes a row that already exists rather than creating one.
2. **Credential exclusion** reuses §21.1's own rule — `is_credential_field`, the same
   predicate the log formatter applies — so "the export path is scrubbed exactly as logs
   are" is one implementation rather than two that can drift. It is deliberately
   over-inclusive: `idempotency_key` is redacted although it is not a secret, which costs
   a diagnostic field and cannot cost a credential.
3. **Soft-deleted accounts are included and flagged**, in the manifest and on the audit
   row. §4.6 retains their data, so omitting them would misrepresent the record and
   including them unmarked would misrepresent their status.
4. **The artifact is short-lived** — its own storage prefix, seven days, matching §4.3's
   `exp/` lifecycle. The source data is retained indefinitely; the extract is not.

The fifth control — access — belongs to the surface that calls this, not to this module.

**Content is not redacted, and that is the point.** §21.1's scrubbing removes
*credentials*; removing message content as well would produce an archive that cannot
answer the question the capability exists for, which is what a turn actually saw.

**Embeddings are excluded**, alone among non-credential columns. A memory's vector is a
regenerable index artifact rather than a record of anything that happened, and a thousand
floats per row would dominate the archive's size while answering nothing an investigation
asks. The fact that a row *has* an embedding survives as a boolean.
"""

from __future__ import annotations

import io
import json
import logging
import uuid
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Final, Protocol

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.inspection import inspect

from eulen.accounts import pictures
from eulen.accounts.institutions import InstitutionEvent, InstitutionExport, InstitutionSeat
from eulen.accounts.metering import (
    CreditBucket,
    CreditLedgerEntry,
    LedgerLine,
    OverageBalance,
    WebSearchQuota,
)
from eulen.accounts.models import (
    AccountAction,
    Consent,
    Exam,
    KitKey,
    PictureModeration,
    ProfilePicture,
    User,
    UserIdentity,
)
from eulen.accounts.subscriptions import EntitlementSnapshot, PlanGrant, Subscription
from eulen.analytics.models import AccountExport, AccountExportStatus
from eulen.chat.attachments import Attachment, MessageAttachment
from eulen.chat.models import (
    AnswerFeedback,
    Generation,
    Message,
    MessageCitation,
    Thread,
    TurnRequest,
    WorkRecordRow,
)
from eulen.data.base import Base, UnknownEnumValue
from eulen.data.objects import RETENTION as _BUCKET_RETENTION
from eulen.data.objects import ObjectStorage, StoragePrefix
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    CorpusDocumentReferences,
    RetrievalEvent,
)
from eulen.memory.models import UserMemory
from eulen.observability.redaction import REDACTED, is_credential_field
from eulen.services.models import (
    DailyActivity,
    Notification,
    NotificationPreference,
    Recap,
)

logger = logging.getLogger(__name__)

MANIFEST_NAME: Final = "manifest.json"
"""The archive's index: what it holds and the object-storage keys it references rather than
contains (§25.4). Who asked for it, and why, is the `account_exports` section — the audit row
is written before the export runs and is carried as a table like any other record."""

ARCHIVE_CONTENT_TYPE: Final = "application/zip"

_configured_retention = _BUCKET_RETENTION[StoragePrefix.ACCOUNT_EXPORT]
if _configured_retention is None:  # pragma: no cover - a change to the table, caught at import
    raise RuntimeError("account exports are regenerable artifacts and expire (§4.3)")
_RETENTION: Final[timedelta] = _configured_retention

EXPIRY_MARGIN: Final = timedelta(hours=1)
"""How much sooner than the bucket's rule the row declares its archive gone. The bucket's
expiry is evaluated asynchronously and never before an object comes of age, and this margin
covers clock skew between this process and the store — the same rule `workspace.exports`
applies to `exp/`, for the same reason: a download link must not be offered in the last hour
of an object's life, when it may already be gone by the time somebody clicks it."""


def expiry_of(export: AccountExport) -> datetime:
    """When the archive `export` names stops being offered for download (§4.3, §25.4)."""
    return (export.completed_at or export.created_at) + _RETENTION - EXPIRY_MARGIN


def is_expired(export: AccountExport, now: datetime) -> bool:
    """Whether an assembled archive's retention has run out, by its own record.

    The audit row outlives the artifact — it is the durable part of §25.4's export, and the
    archive is not — so this answers only whether there is still something to fetch.

    **The clock is enough here, where `workspace.exports.settle` also asks the store.** A
    user export can end `ready` with nothing stored — a render that produced no object — which
    no amount of arithmetic would catch. This archive's key is written only by the run that
    stored it, so a non-null key means an object existed at `completed_at`, and the bucket's
    rule can only remove it at or after its age reaches the retention. Asking the store would
    add a request per row to an operator's audit listing to learn what the row already knows.
    """
    if export.storage_key is None:
        return False
    return expiry_of(export) <= now


EXCLUDED_COLUMNS: Final[frozenset[str]] = frozenset({"embedding", "search_vector"})
"""Non-credential columns kept out of the archive by name.

Neither entry is a security exclusion — see the module docstring. Credentials are excluded by
§21.1's predicate rather than by this list, because a list is a thing someone forgets to add to
and a predicate is not. What is here is the pair of columns the archive cannot carry: a vector,
because a thousand floats per row answer nothing an investigation asks, and a `tsvector`, because
it is text-search machinery rather than a record and is not JSON at all.
"""

OMITTED_COLUMNS: Final[dict[str, frozenset[str]]] = {
    "institution_events": frozenset(
        {"actor", "evidence", "seats", "discount", "stripe_event_id", "stripe_invoice_id"}
    ),
    "kit_requests": frozenset({"request_seal"}),
}
"""Columns of a carried table that are someone else's record rather than the subject's, by table.

**`institution_events`** (the founders' decision of 2026-12-13). The archive carries the rows that
name the subject as an institution's admin, and what concerns the subject in them: which event it
was (`kind`), when (`at`), the two accounts it named, the standing it moved the licence between
(`from_status`, `to_status`) and the term a provisioning set (`paid_through`, the event's own term,
so part of what the event was). Left out is the operator's own record of the act: who acted
(`actor`) and what they relied on (`evidence`), the institution's contract terms (`seats` and
`discount`), and the processor's identifiers, which only a Stripe report carries and no carried
row is. Omitted rather than redacted: the field is not a
credential hidden from the reader, it is not part of this record at all.

**`kit_requests`.** `request_seal` tells a resent request from another one and says nothing of
either (`kit.models.KitRequest`).

A name, never a pattern: a column a later migration adds to one of these tables is carried until
someone decides otherwise, as `row_of` carries every column by default.
"""


@dataclass(frozen=True, slots=True)
class TableExtract:
    """One table's contribution to the archive."""

    name: str
    rows: tuple[dict[str, Any], ...]

    def as_jsonl(self) -> bytes:
        """Newline-delimited JSON, as §25.4 specifies the archive's per-table format.

        NDJSON rather than one JSON array per file, because an investigation streams
        these — `jq` over a line at a time — and because a partially written array is
        unreadable while a partially written NDJSON file is just shorter.
        """
        return "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in self.rows
        ).encode("utf-8")


@dataclass(frozen=True, slots=True)
class Archive:
    """The assembled export, before it is stored."""

    subject_user_id: uuid.UUID
    subject_deleted: bool
    manifest: dict[str, Any]
    tables: tuple[TableExtract, ...]

    def as_zip(self) -> bytes:
        """One archive per account (§25.4), as a deterministic zip.

        `ZIP_DEFLATED`, because these are text tables and an uncompressed archive of a
        long conversation history is several times larger for no gain. Entries are
        written in a fixed order with a fixed timestamp so two exports of unchanged data
        produce identical bytes — which matters because §32.22 content-addresses what is
        stored, and a nondeterministic archive would store a new object on every re-run of
        an investigation that changed nothing.
        """
        buffer = io.BytesIO()
        manifest = json.dumps(self.manifest, ensure_ascii=False, sort_keys=True, indent=2).encode(
            "utf-8"
        )
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for entry, payload in (
                (MANIFEST_NAME, manifest),
                *((f"{table.name}.jsonl", table.as_jsonl()) for table in self.tables),
            ):
                info = zipfile.ZipInfo(entry, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, payload)
        return buffer.getvalue()


def _serialise(value: object) -> Any:
    """One column value, as JSON.

    `Decimal` becomes a string rather than a float for the reason §25.2's cost rows do:
    the credit and dollar columns are exact, and an archive that rounded them would be an
    archive a reconciliation cannot be run against.
    """
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum | UnknownEnumValue):
        # An `UnknownEnumValue` is a stored label this release does not know (a row a later
        # release wrote, read after a rollback); the archive carries it as stored.
        return value.value
    if isinstance(value, list | tuple):
        return [_serialise(item) for item in value]
    return value


def row_of(instance: Base) -> dict[str, Any]:
    """One mapped row as a JSON object, credentials excluded (§25.4, §21.1).

    Built from the mapper's own columns rather than from a hand-kept field list per table.
    A list would be a second place to remember a schema change, and the failure mode of
    forgetting is silent: a column added by a later phase would simply be absent from
    every archive, and nobody would notice until an investigation needed it. The one exception is
    `OMITTED_COLUMNS`, each named and explained there.
    """
    mapper = inspect(type(instance))
    omitted = OMITTED_COLUMNS.get(type(instance).__tablename__, frozenset())
    row: dict[str, Any] = {}
    for column in mapper.column_attrs:
        name = column.key
        if name in omitted:
            continue
        if name in EXCLUDED_COLUMNS:
            # Present as a fact rather than as a value: whether a memory had been embedded
            # is part of the record, the vector is not.
            row[f"has_{name}"] = getattr(instance, name) is not None
            continue
        row[name] = REDACTED if is_credential_field(name) else _serialise(getattr(instance, name))
    return row


async def _extract(session: AsyncSession, name: str, statement: Select[Any]) -> TableExtract:
    result = await session.execute(statement)
    return TableExtract(name=name, rows=tuple(row_of(row) for row in result.scalars().all()))


OUT_OF_SCOPE: Final[dict[str, str]] = {
    "device_signals": (
        "§25.4's credential-exclusion control names this one outright: no raw device signals. "
        "A browser fingerprint and an IP hash are the account's identifiers, not its record."
    ),
    "due_work": (
        "The scheduler's own queue and claim state. Its `owner_user_id` is who a job belongs to, "
        "and its `reference` names a job — operational machinery rather than a fact about the "
        "account. What the job *did* is in the tables its work wrote."
    ),
    "account_erasures": (
        "The operator's record that an erased account was erased (§4.6). There is nothing left to "
        "export once it exists."
    ),
    "disposable_domains": "Reference data: a domain list, with no account in it.",
    "announcements": (
        "Platform content: the notices operators publish to every account, with no account in "
        "them. Which of them this account closed, and when, is its record, in "
        "`announcement_dismissals`."
    ),
    "account_notices": (
        "Platform content: the notices of a change emailed to every account, with no account in "
        "them. Which of them this account was sent, and when, is its record, in "
        "`account_notice_deliveries`."
    ),
    "universities": "Reference data: the institution lookup, with no account in it.",
    "majors": "Reference data: the field-of-study lookup, with no account in it.",
    "programmes": "Reference data: which university offers which major, with no account in it.",
    "courses": (
        "Reference data: the course catalogue, with no account in it. Which course each of the "
        "account's files, card sets, conversations and tasks belongs to is in those rows' own "
        "`course_id`, or `course_ids` for files."
    ),
    "programme_courses": "Reference data: each programme's study plan, with no account in it.",
    "catalogue_imports": "Which release of the course catalogue is loaded, with no account in it.",
    "institutions": (
        "Reference data: the institutional customer, which is not the subject. A seat the "
        "account *holds* is exported (`institution_seats`)."
    ),
    "source_records": (
        "The shared external-source cache (§10.7): DOI metadata fetched for whoever asked first. "
        "An account's own fetches are in `retrieval_events`."
    ),
    "web_cache": (
        "The shared scraped-content cache (§10.10), the same for every account that reads the "
        "same URL. Another account's fetch is not this account's record, and this account's is "
        "already named by its `retrieval_events` rows."
    ),
    "stripe_events": (
        "Stripe's own webhook log, keyed by Stripe's event id with no account column. The "
        "account's part in it is `subscriptions`, `entitlement_snapshots` and "
        "`overage_purchases`."
    ),
    "outbound_events": (
        "§23.3's platform outbox: the signed aggregate feed to Track A, which is not the "
        "account's record and is never assembled per person."
    ),
    "memory_event_outbox": (
        "§11.6's queue in front of the Tinybird memory event log: ids, an action and a category "
        "owed to an analytics copy, deleted once sent. Operational machinery like `due_work`; "
        "the facts themselves are in `user_memories`, which the archive carries."
    ),
    "call_exposures": (
        "The 31-day cost ceiling's record of provider calls still in flight (§32.108): a row "
        "lives for the length of one call and says only the most that call could cost and "
        "whether Eulen or the student pays for it. What the call did cost is the student's "
        "record, in `ledger_lines`."
    ),
    "balance_movements": (
        "§4.4's economic outbox (`eulen.accounts.movements`): the queue that carries an effect "
        "into the live balances, not the record of what was charged. That record is "
        "the action and its settlement in `credit_ledger` with its `ledger_lines`, and a grant in "
        "`overage_purchases`; what the movement row adds is the queue's own bookkeeping — the "
        "operation's name, whether the apply has landed, and how often it was attempted — while "
        "a row still `pending` describes a move that has not happened."
    ),
    "corpus_page_images": (
        "Derived and content-addressed: a page render belongs to the corpus document, and one is "
        "shared across every account whose upload produced the same bytes (§32.22). Its storage "
        "key is not in the manifest for the same reason."
    ),
    "corpus_document_pages": (
        "Derived measurements of a corpus document the archive already carries as "
        "`corpus_chunks`: per page, a character count, the quality flags its gates gave it and "
        "whether OCR read it (§32.92). Describes the reading, not the student's content."
    ),
    "corpus_page_embeddings": "A vector, for the reason `EXCLUDED_COLUMNS` gives.",
    "corpus_chunk_embeddings": "A vector, for the reason `EXCLUDED_COLUMNS` gives.",
    "corpus_lexeme_frequencies": (
        "Corpus-wide statistics for retrieval's absolute match strength (the trailhead "
        "evaluation's F1): how many current chunks carry each lexeme of a text-search "
        "configuration. Keyed by configuration and lexeme with no account in it — a count of "
        "words in the corpus, attributable to nobody."
    ),
    "corpus_lexeme_totals": (
        "The denominator of the statistic beside it: how many current chunks each "
        "configuration has lexed. Not this account's record, for the same reason."
    ),
    "ocr_page_results": (
        "The OCR engine's checkpointed per-page work, whose text the archive already carries as "
        "`corpus_chunks` — the purchased artifact rather than the purchase."
    ),
}
"""Every table the archive deliberately does not carry, and why (§25.4).

**Nothing is here for being inconvenient.** The two kinds of entry are *not this account's record*
— reference data, a shared cache, the platform's own queue, outbox and webhook log — and *already
somewhere else in this archive*, which is the case for the derived artifacts. `device_signals` is
the one exclusion §25.4 makes itself.

A table absent from both this mapping and `extracts` is a table nobody decided about, and
`tests/eulen/analytics/test_account_export.py` fails for it. That is the point: the failure is the
question "does this belong in a person's record?", asked at the moment a table is added rather
than during an investigation that needs it.
"""


class AccountRows(Protocol):
    """One block's share of an account's archive, for a block this module may not import
    (§25.4, D6(a)).

    `tables` is each table the block owns that names an account, mapped to the one query that
    scopes it to the subject; `storage_keys` is each class of stored object its rows point at,
    mapped to a query selecting their keys. `agent.account_rows.AgentAccountRows`,
    `workspace.account_rows.WorkspaceAccountRows`, `billing.account_rows.BillingAccountRows` and
    `retention.account_rows.RetentionAccountRows` satisfy it structurally.
    """

    def tables(self, subject_user_id: uuid.UUID) -> Mapping[str, Select[Any]]: ...

    def storage_keys(self, subject_user_id: uuid.UUID) -> Mapping[str, Select[Any]]: ...


class ContributionError(RuntimeError):
    """The blocks' contributions do not fit the archive: a table this module places that no block
    contributed, one contributed twice, or one contributed that this module does not place. A
    composition defect, refused before anything is read rather than an archive quietly missing a
    table or carrying one nobody reviewed."""


def _merged(parts: Sequence[Mapping[str, Select[Any]]]) -> dict[str, Select[Any]]:
    merged: dict[str, Select[Any]] = {}
    for part in parts:
        for name, statement in part.items():
            if name in merged:
                raise ContributionError(f"{name} is contributed by two blocks")
            merged[name] = statement
    return merged


class _Contributed:
    """The contributions, taken one name at a time; what is left over was placed nowhere."""

    def __init__(self, parts: Sequence[Mapping[str, Select[Any]]]) -> None:
        self._left = _merged(parts)

    def take(self, name: str) -> tuple[str, Select[Any]]:
        try:
            return name, self._left.pop(name)
        except KeyError:
            raise ContributionError(f"no block contributed {name}") from None

    def done(self) -> None:
        if self._left:
            raise ContributionError(f"contributed but placed nowhere: {sorted(self._left)}")


def extracts(
    subject_user_id: uuid.UUID, rows: Sequence[AccountRows]
) -> tuple[tuple[str, Select[Any]], ...]:
    """Every `(table, query)` the archive carries for one account, in manifest order (§25.4).

    **Pure, and that is a requirement rather than an accident.** The coverage test above compares
    this function's names against the mapped schema without a database, so what the archive
    carries is checkable on a host that has none — and the same property is what lets an operator
    read the whole scope of a bulk-PII operation as one list instead of by tracing twenty joins.

    **Every query is scoped to this one account, and the ones that cannot be are scoped through
    it** — the same tenant boundary §32.21 puts in application code everywhere else, applied to
    the one surface that reads a person's entire record. Three shapes appear below and no others:
    a column on the row (`X.user_id == subject`), a subquery through something the subject owns
    (`X.document_id.in_(select(...))`), or the one case where the subject is the *subject* of
    somebody else's row (`study_group_reports`, `institution_seats`), which is named where it
    happens.
    """
    subject_threads = select(Thread.id).where(Thread.user_id == subject_user_id).scalar_subquery()
    # The subject's messages are the ones they wrote — in their own threads **and** in threads
    # other students shared with them through a study group (§16.5) — plus the null-author rows
    # of those threads, which predate sharing and so are the creator's own.
    #
    # **Not every message in their own threads.** A thread the subject shared with a group
    # holds other members' words too, and those are theirs: exporting `thread_id in
    # subject_threads` on its own would put another student's `content`, `reasoning_content`
    # and `deleted_at` in this account's archive. `author_user_id` is null only on rows
    # written before threads could be shared, when the creator was the only possible author
    # (`Message.author_user_id` records that reading), so the second half takes exactly those
    # rows and nothing of anyone else's.
    #
    # The two halves are also what keeps `message_citations` and `message_attachments`
    # scoped: both hang off `subject_messages`.
    subjects_messages = or_(
        Message.author_user_id == subject_user_id,
        and_(Message.thread_id.in_(subject_threads), Message.author_user_id.is_(None)),
    )
    subject_messages = select(Message.id).where(subjects_messages).scalar_subquery()
    contributed = _Contributed([block.tables(subject_user_id) for block in rows])
    subject_corpus = (
        select(CorpusDocument.id)
        .where(CorpusDocument.owner_user_id == subject_user_id)
        .scalar_subquery()
    )
    subject_generations = (
        select(Generation.id).where(Generation.user_id == subject_user_id).scalar_subquery()
    )

    ordered = (
        ("users", select(User).where(User.id == subject_user_id)),
        ("user_identities", select(UserIdentity).where(UserIdentity.user_id == subject_user_id)),
        # What the account agreed to, in which version and language, and when (§5.7).
        (
            "consents",
            select(Consent).where(Consent.user_id == subject_user_id).order_by(Consent.version),
        ),
        # §16.6: the pictures the account holds — its upload, its provider's — whose objects the
        # manifest lists under `profile_pictures`.
        (
            "profile_pictures",
            select(ProfilePicture).where(ProfilePicture.user_id == subject_user_id),
        ),
        # §16.6: what operators did to those pictures, and on what evidence — the account's own
        # record, as `users.picture_suspended_at` is its current suspension.
        (
            "picture_moderations",
            select(PictureModeration).where(PictureModeration.user_id == subject_user_id),
        ),
        # §5.8: each time an operator suspended, closed or reopened it, and why.
        (
            "account_actions",
            select(AccountAction)
            .where(AccountAction.user_id == subject_user_id)
            .order_by(AccountAction.at),
        ),
        # The Eulen Kit keys it made, without what would use one (§5.9): `secret_hash` is redacted.
        (
            "kit_keys",
            select(KitKey).where(KitKey.user_id == subject_user_id).order_by(KitKey.created_at),
        ),
        contributed.take("kit_requests"),
        # The exam dates the account saved (§32.130).
        ("exams", select(Exam).where(Exam.user_id == subject_user_id).order_by(Exam.on_date)),
        ("subscriptions", select(Subscription).where(Subscription.user_id == subject_user_id)),
        (
            "entitlement_snapshots",
            select(EntitlementSnapshot).where(EntitlementSnapshot.user_id == subject_user_id),
        ),
        # §19.7: each plan staff gave the account free, by whom and why, and how it ended.
        (
            "plan_grants",
            select(PlanGrant)
            .where(PlanGrant.user_id == subject_user_id)
            .order_by(PlanGrant.created_at),
        ),
        # The seat the account holds. Scoped by `redeemed_by_user_id` rather than by a `user_id`
        # it does not have, because a seat is the institution's row until a student redeems it.
        (
            "institution_seats",
            select(InstitutionSeat).where(InstitutionSeat.redeemed_by_user_id == subject_user_id),
        ),
        # The student lists the account downloaded as an institution's admin (§19.6): its own act,
        # scoped by the column naming who took the file.
        (
            "institution_exports",
            select(InstitutionExport).where(InstitutionExport.admin_user_id == subject_user_id),
        ),
        # The designations that made the account an institution's admin or took that role from it
        # (§19.6) — a grant of sight of every seat holder's address and usage, and its end — and a
        # provisioning that named it as the first admin. Scoped by the two columns naming it; an
        # institution's other history (a provisioning without an admin, lapses, renewals, Stripe's
        # reports on its invoice) names no account and is not this one's.
        (
            "institution_events",
            select(InstitutionEvent)
            .where(
                or_(
                    InstitutionEvent.admin_user_id == subject_user_id,
                    InstitutionEvent.previous_admin_user_id == subject_user_id,
                )
            )
            .order_by(InstitutionEvent.at, InstitutionEvent.created_at),
        ),
        ("credit_buckets", select(CreditBucket).where(CreditBucket.user_id == subject_user_id)),
        (
            "web_search_quota",
            select(WebSearchQuota).where(WebSearchQuota.user_id == subject_user_id),
        ),
        (
            "overage_balances",
            select(OverageBalance).where(OverageBalance.user_id == subject_user_id),
        ),
        contributed.take("overage_purchases"),
        contributed.take("seat_fallback_consents"),
        contributed.take("seat_fallback_charges"),
        contributed.take("plan_renewal_stops"),
        ("threads", select(Thread).where(Thread.user_id == subject_user_id)),
        ("messages", select(Message).where(subjects_messages).order_by(Message.created_at)),
        (
            "turn_requests",
            select(TurnRequest)
            .where(TurnRequest.author_user_id == subject_user_id)
            .order_by(TurnRequest.created_at),
        ),
        ("generations", select(Generation).where(Generation.user_id == subject_user_id)),
        # The work records of the account's own private threads (§8.6.1). A shared thread's
        # record is made of every member's words, as its messages are, so it is not one
        # account's to export — the `messages` rule above, applied to what is derived from them.
        (
            "work_records",
            select(WorkRecordRow)
            .where(
                WorkRecordRow.thread_id.in_(
                    select(Thread.id)
                    .where(Thread.user_id == subject_user_id, Thread.shared_thread_id.is_(None))
                    .scalar_subquery()
                )
            )
            .order_by(WorkRecordRow.created_at),
        ),
        (
            "message_citations",
            select(MessageCitation).where(MessageCitation.message_id.in_(subject_messages)),
        ),
        # How the account rated answers, with its reasons and its own notes (§7.10). Its own
        # rows by `user_id`, in any thread it could read — never another reader's rating.
        (
            "answer_feedback",
            select(AnswerFeedback)
            .where(AnswerFeedback.user_id == subject_user_id)
            .order_by(AnswerFeedback.created_at),
        ),
        # What a turn asked the retrieval layer for and what it was allowed to see (§10.1.1) —
        # the closest thing in the schema to "what this turn actually saw" without the prompt.
        (
            "retrieval_events",
            select(RetrievalEvent).where(RetrievalEvent.generation_id.in_(subject_generations)),
        ),
        (
            "attachments",
            select(Attachment).where(Attachment.owner_user_id == subject_user_id),
        ),
        (
            "message_attachments",
            select(MessageAttachment).where(MessageAttachment.message_id.in_(subject_messages)),
        ),
        (
            "user_memories",
            select(UserMemory).where(UserMemory.user_id == subject_user_id),
        ),
        contributed.take("library_items"),
        contributed.take("reading_positions"),
        contributed.take("page_reads"),
        # The Library's own material: the document a Library item points at, the passages a turn
        # was allowed to ground on, and the bibliography read out of it.
        (
            "corpus_documents",
            select(CorpusDocument).where(CorpusDocument.owner_user_id == subject_user_id),
        ),
        ("corpus_chunks", select(CorpusChunk).where(CorpusChunk.document_id.in_(subject_corpus))),
        (
            "corpus_document_references",
            select(CorpusDocumentReferences).where(
                CorpusDocumentReferences.document_id.in_(subject_corpus)
            ),
        ),
        contributed.take("reference_import_records"),
        contributed.take("reference_manager_connections"),
        contributed.take("reference_file_imports"),
        contributed.take("documents"),
        contributed.take("document_revisions"),
        contributed.take("document_citations"),
        contributed.take("document_edit_requests"),
        contributed.take("document_feedback"),
        contributed.take("card_sets"),
        contributed.take("cards"),
        contributed.take("card_set_attempts"),
        contributed.take("card_attempts"),
        contributed.take("card_schedules"),
        contributed.take("exports"),
        contributed.take("scheduled_tasks"),
        contributed.take("task_runs"),
        contributed.take("deep_research_runs"),
        contributed.take("deep_research_trail_items"),
        contributed.take("council_sessions"),
        contributed.take("council_takes"),
        contributed.take("council_trail_items"),
        (
            "credit_ledger",
            select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == subject_user_id),
        ),
        ("ledger_lines", select(LedgerLine).where(LedgerLine.user_id == subject_user_id)),
        ("notifications", select(Notification).where(Notification.user_id == subject_user_id)),
        (
            "notification_preferences",
            select(NotificationPreference).where(NotificationPreference.user_id == subject_user_id),
        ),
        contributed.take("announcement_dismissals"),
        # §17.6: each notice of a change it was emailed, and when.
        contributed.take("account_notice_deliveries"),
        ("daily_activity", select(DailyActivity).where(DailyActivity.user_id == subject_user_id)),
        ("recaps", select(Recap).where(Recap.user_id == subject_user_id)),
        contributed.take("study_groups"),
        contributed.take("study_group_members"),
        contributed.take("study_group_invites"),
        contributed.take("study_group_reports"),
        contributed.take("study_group_card_sets"),
        contributed.take("study_group_events"),
        # Who assembled this person's record, and why. Included because it is a fact about the
        # account's own record — and because an investigation that finds a previous archive wants
        # to be able to say who asked for it.
        (
            "account_exports",
            select(AccountExport).where(AccountExport.subject_user_id == subject_user_id),
        ),
    )
    contributed.done()
    return ordered


async def assemble(
    session: AsyncSession, subject_user_id: uuid.UUID, rows: Sequence[AccountRows]
) -> Archive:
    """Build one account's complete archive (§25.4).

    What it carries, and the scoping each query applies, is `extracts` — read there. What this
    function adds is the account's existence and the manifest.

    Soft-deleted rows are included throughout: §25.4 names `messages` "including soft-deleted
    rows" and `user_memories` "including superseded rows", and the account itself is included
    whether or not it is deleted. None of the queries filters on a soft-deletion column, which is
    what makes that true rather than promised — and `test_account_export` pins it.
    """
    subject = await session.get(User, subject_user_id)
    if subject is None:
        raise SubjectNotFoundError(subject_user_id)

    tables = tuple(
        [
            await _extract(session, name, statement)
            for name, statement in extracts(subject_user_id, rows)
        ]
    )

    keys = await _object_keys(session, subject_user_id, rows)
    return Archive(
        subject_user_id=subject_user_id,
        subject_deleted=subject.deleted_at is not None,
        manifest={
            # **Nothing here is about the run.** `assembled_at` lived in this manifest and was
            # the one thing that made two exports of unchanged data differ; §32.22
            # content-addresses what is stored, so a re-run that changed nothing must reach
            # the same object. When this archive was assembled is on the audit row
            # (`account_exports.completed_at`), which is where an investigation reads it.
            "subject_user_id": str(subject_user_id),
            # §25.4's fifth control, in the archive itself as well as on the audit row.
            "subject_deleted": subject.deleted_at is not None,
            "tables": {table.name: len(table.rows) for table in tables},
            # §25.4: a manifest of object-storage keys "rather than the objects
            # themselves". The archive references them; an operator with bucket access
            # fetches what they need.
            "object_storage_keys": keys,
        },
        tables=tables,
    )


async def _object_keys(
    session: AsyncSession, subject_user_id: uuid.UUID, rows: Sequence[AccountRows]
) -> dict[str, list[str]]:
    """The storage keys this account's record references (§25.4, §4.3).

    Four classes, and all named rather than inlined: chat attachments and Library
    uploads, which are the student's own files, generated exports, which are regenerable
    artifacts that may already have expired, and the account's profile pictures at each of
    their stored sizes (§16.6). Rendered page images are omitted deliberately —
    they belong to the corpus document rather than to the account, and a content-addressed
    page image is shared across every student whose upload produced the same bytes (§32.22).
    """
    keys: dict[str, list[str]] = {}
    for name, statement in storage_key_queries(subject_user_id, rows):
        found = await session.execute(statement)
        keys[name] = sorted({key for key in found.scalars().all() if key})
    return keys


def storage_key_queries(
    subject_user_id: uuid.UUID, rows: Sequence[AccountRows]
) -> tuple[tuple[str, Select[Any]], ...]:
    """Each class of stored object the manifest names, with the query selecting its keys, in
    manifest order: chat attachments here, and `workspace`'s Library uploads and exports from its
    contribution. Pure, for the reason `extracts` is."""
    contributed = _Contributed([block.storage_keys(subject_user_id) for block in rows])
    ordered = (
        (
            "attachments",
            select(Attachment.storage_key).where(Attachment.owner_user_id == subject_user_id),
        ),
        contributed.take("library_uploads"),
        contributed.take("exports"),
        # §16.6: every stored size of every picture the account holds.
        ("profile_pictures", pictures.object_keys_query(subject_user_id)),
    )
    contributed.done()
    return ordered


class SubjectNotFoundError(LookupError):
    """No account with that id, deleted or otherwise.

    Distinct from a soft-deleted account, which is exported and flagged. This is the id
    naming nobody at all, and it is an error rather than an empty archive because an empty
    archive would look like an account with no activity.
    """

    def __init__(self, subject_user_id: uuid.UUID) -> None:
        self.subject_user_id = subject_user_id
        super().__init__(f"No account {subject_user_id} exists to export.")


async def request(
    session: AsyncSession,
    *,
    subject_user_id: uuid.UUID,
    requested_by: str,
    reason: str,
) -> AccountExport:
    """Write §25.4's audit row. Does not commit, and does not run the export.

    Separated from `run` deliberately, and this is the control rather than a convenience:
    the row is written *before* the export runs, so an export that was requested and never
    completed — abandoned, crashed, cancelled — still leaves a trace of who asked and why.
    """
    row = AccountExport(
        subject_user_id=subject_user_id,
        requested_by=requested_by,
        reason=reason,
        status=AccountExportStatus.REQUESTED,
    )
    session.add(row)
    await session.flush()
    logger.info(
        "Account export requested",
        extra={
            "account_export_id": str(row.id),
            "subject_user_id": str(subject_user_id),
            "requested_by": requested_by,
        },
    )
    return row


async def run(
    session: AsyncSession,
    storage: ObjectStorage,
    export: AccountExport,
    *,
    at: datetime,
    rows: Sequence[AccountRows],
) -> AccountExport:
    """Assemble the archive, store it, and close the audit row.

    Idempotent in the way §24.3 requires: an export already `ready` or `failed` is
    returned untouched, so a retried job neither re-assembles a completed archive nor
    reopens a closed audit row.
    """
    if export.status in (AccountExportStatus.READY, AccountExportStatus.FAILED):
        return export

    export.status = AccountExportStatus.RUNNING
    await session.flush()

    archive = await assemble(session, export.subject_user_id, rows)
    key = await storage.put(
        StoragePrefix.ACCOUNT_EXPORT, archive.as_zip(), content_type=ARCHIVE_CONTENT_TYPE
    )

    export.status = AccountExportStatus.READY
    export.subject_deleted = archive.subject_deleted
    export.storage_key = key
    export.completed_at = at
    await session.flush()
    logger.info(
        "Account export completed",
        extra={
            "account_export_id": str(export.id),
            "subject_user_id": str(export.subject_user_id),
            "subject_deleted": archive.subject_deleted,
        },
    )
    return export


async def fail(
    session: AsyncSession, export: AccountExport, *, reason: str, at: datetime
) -> AccountExport:
    """Close the audit row on a failure, with the reason on it (§24.3).

    A durable failure record rather than an exception that reaches only a log: §24.3
    requires a job that exhausts its retries to write one, and an audit row stuck at
    `running` forever would be indistinguishable from an export still in flight.
    """
    export.status = AccountExportStatus.FAILED
    export.error_reason = reason
    export.completed_at = at
    await session.flush()
    return export


async def listing(
    session: AsyncSession, *, subject_user_id: uuid.UUID | None = None, limit: int = 50
) -> Sequence[AccountExport]:
    """The audit trail, newest first — optionally for one account.

    The reason the audit row is worth having: "who assembled a complete record of this
    person, and why" is a question somebody eventually asks, and it has to be answerable
    without reading a log archive.
    """
    statement = select(AccountExport).order_by(AccountExport.created_at.desc()).limit(limit)
    if subject_user_id is not None:
        statement = statement.where(AccountExport.subject_user_id == subject_user_id)
    result = await session.execute(statement)
    return result.scalars().all()


__all__ = [
    "ARCHIVE_CONTENT_TYPE",
    "EXCLUDED_COLUMNS",
    "EXPIRY_MARGIN",
    "MANIFEST_NAME",
    "OMITTED_COLUMNS",
    "OUT_OF_SCOPE",
    "Archive",
    "SubjectNotFoundError",
    "TableExtract",
    "assemble",
    "expiry_of",
    "extracts",
    "fail",
    "is_expired",
    "listing",
    "request",
    "row_of",
    "run",
]
