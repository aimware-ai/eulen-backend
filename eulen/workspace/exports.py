"""What may be exported, in which formats, and by whom (§16.4).

**§16.4's table, as data, checked in two places.** The route checks before a row is written,
so a request that can never be rendered is refused with the reason rather than accepted and
failed a minute later on a worker; the job checks again when it renders, because the
subject may have been deleted in between. One function answers both, so the two can never
disagree about what is exportable.

Every subject is the requester's own or it does not exist (§21.2): another student's
document, message or deliberation is refused exactly as an id that names nothing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent.models import (
    CouncilSession,
    CouncilStage,
    CouncilTake,
    DeepResearchRun,
    ScheduledTask,
    TaskRun,
)
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageRole
from eulen.retention import recap
from eulen.workspace.models import (
    CardSet,
    Document,
    EditorKind,
    ExportFormat,
    ExportSubjectKind,
    LibraryItem,
)

DOCUMENT_FORMATS: Final[dict[EditorKind, frozenset[ExportFormat]]] = {
    EditorKind.DOC: frozenset({ExportFormat.DOCX, ExportFormat.PDF}),
    EditorKind.SHEET: frozenset({ExportFormat.XLSX, ExportFormat.CSV}),
    EditorKind.SLIDES: frozenset({ExportFormat.PPTX, ExportFormat.PDF}),
}
"""§16.4's rows for Writer: prose, spreadsheet and slide deck."""

SUBJECT_FORMATS: Final[dict[ExportSubjectKind, frozenset[ExportFormat]]] = {
    ExportSubjectKind.LIBRARY_ITEM: frozenset({ExportFormat.BIBTEX, ExportFormat.RIS}),
    ExportSubjectKind.CARD_SET: frozenset({ExportFormat.CSV}),
    ExportSubjectKind.MESSAGE: frozenset({ExportFormat.DOCX, ExportFormat.PDF}),
    ExportSubjectKind.COUNCIL_SESSION: frozenset({ExportFormat.DOCX, ExportFormat.PDF}),
}
"""§16.4's other rows. A document's formats depend on its editor, so it is not listed here."""


class SubjectNotFoundError(LookupError):
    """Not the requester's, deleted, or never existed — one refusal for all three (§21.2)."""


class NotExportableError(ValueError):
    """The subject exists and is the requester's, and §16.4 offers no such export of it."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class Report:
    """A message or deliberation an export renders: its title and the text written."""

    title: str
    text: str
    message_id: uuid.UUID | None
    """The message whose verified citations belong to this text, where there is one."""


async def check(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    subject_kind: ExportSubjectKind,
    subject_id: uuid.UUID,
    export_format: ExportFormat,
) -> None:
    """Refuse an export §16.4 does not offer, or of a subject that is not the requester's."""
    if subject_kind is ExportSubjectKind.DOCUMENT:
        document = await session.get(Document, subject_id)
        if document is None or document.user_id != owner_id or document.deleted_at is not None:
            raise SubjectNotFoundError
        if export_format not in DOCUMENT_FORMATS[document.kind]:
            raise NotExportableError(
                f"a {document.kind.value} document is exported as "
                f"{_names(DOCUMENT_FORMATS[document.kind])}"
            )
        return

    offered = SUBJECT_FORMATS[subject_kind]
    if subject_kind is ExportSubjectKind.LIBRARY_ITEM:
        item = await session.get(LibraryItem, subject_id)
        if item is None or item.user_id != owner_id:
            raise SubjectNotFoundError
    elif subject_kind is ExportSubjectKind.CARD_SET:
        card_set = await session.get(CardSet, subject_id)
        if card_set is None or card_set.user_id != owner_id:
            raise SubjectNotFoundError
    else:
        await report(session, owner_id=owner_id, subject_kind=subject_kind, subject_id=subject_id)
    if export_format not in offered:
        raise NotExportableError(
            f"a {subject_kind.value.replace('_', ' ')} is exported as {_names(offered)}"
        )


async def report(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    subject_kind: ExportSubjectKind,
    subject_id: uuid.UUID,
) -> Report:
    """The text an exportable message or Council deliberation holds (§16.4).

    **A message is exportable only when it is a report**: a Deep Research run's write-up, or
    an agent task's result posted to a thread. An ordinary chat answer is §16.4's "— (in
    conversation)" row, and is refused. **A deliberation is exported as its synthesis only**
    (§16.4: "synthesis only, by default"), and only once one exists.

    **Anyone who can read a report may export it** (§16.5.1). Exporting renders what the
    student can already read, so it follows reading exactly: a thread's creator, and in a
    shared thread every member the group still admits — including the student who paid for
    it, whoever created the thread. A participant who has lost access keeps the report in
    their own copy of the thread, which is theirs to export; a copy is recognised as the
    report it copies (`chat.service.origin`). Access is read from the student's live plan
    here, because the render job re-checks it with no request to read it from.
    """
    if subject_kind is ExportSubjectKind.COUNCIL_SESSION:
        council = await session.get(CouncilSession, subject_id)
        if council is None or council.user_id != owner_id:
            raise SubjectNotFoundError
        synthesis = (
            await session.execute(
                select(CouncilTake.content).where(
                    CouncilTake.session_id == subject_id,
                    CouncilTake.stage == CouncilStage.SYNTHESIS,
                )
            )
        ).scalar_one_or_none()
        if synthesis is None:
            raise NotExportableError("this deliberation has no synthesis yet")
        return Report(title=council.question, text=synthesis, message_id=None)

    message = await session.get(Message, subject_id)
    if message is None or message.deleted_at is not None:
        raise SubjectNotFoundError
    subscription = await resolve_subscription(session, owner_id)
    try:
        await chat_service.readable(
            session,
            message.thread_id,
            owner_id,
            entitled=entitlements_for(subscription).study_group_membership,
        )
    except errors.ApiError as refused:
        raise SubjectNotFoundError from refused
    if message.role is not MessageRole.ASSISTANT:
        raise NotExportableError("only a report is exported, not a message a student sent")

    origin = chat_service.origin(message)
    research = (
        await session.execute(
            select(DeepResearchRun.query).where(DeepResearchRun.message_id == origin).limit(1)
        )
    ).scalar_one_or_none()
    if research is not None:
        return Report(title=research, text=message.content, message_id=message.id)
    task = (
        await session.execute(
            select(ScheduledTask.instruction)
            .join(TaskRun, TaskRun.task_id == ScheduledTask.id)
            .where(TaskRun.result_ref == str(origin))
            .limit(1)
        )
    ).scalar_one_or_none()
    if task is not None:
        return Report(title=recap.label(task), text=message.content, message_id=message.id)
    raise NotExportableError("a chat answer stays in the conversation and is not exported")


def _names(formats: frozenset[ExportFormat]) -> str:
    return " or ".join(sorted(format_.value for format_ in formats))


__all__ = [
    "DOCUMENT_FORMATS",
    "SUBJECT_FORMATS",
    "NotExportableError",
    "Report",
    "SubjectNotFoundError",
    "check",
    "report",
]
