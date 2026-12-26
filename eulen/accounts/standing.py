"""Suspending, closing and reopening an account, by an operator (§5.8, Terms 15).

The Terms let Eulen suspend or close an account for a serious or repeated breach, for money owed, or
where the law asks for it. They promise that the person is told why, and that a person looks again
when they ask. So each act carries the reason in both languages, emails it, and can be undone.

**Nothing is erased.** An account shut out keeps everything in it, because a review may open it
again. The one lasting effect is on a closed account's plan, which stops renewing
(`billing.departures`): nobody is charged for something they cannot use.

**It is enforced where every request is authenticated** (`dependencies`). What still works is
cancelling a plan and deleting the account.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.account_email import AccountMailer, Delivery
from eulen.accounts.copy import LocalisedText
from eulen.accounts.email_layout import APP_ICON, DesignedMessage, Email, Isolated, Sentence, render
from eulen.accounts.models import AccountAction, Language, User
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database

logger = logging.getLogger(__name__)

SUPPORT: Final = "support@eulen.ai"
"""Where the Terms (15.5) have a person write to have a decision looked at again."""

SEND_TIMEOUT_SECONDS: Final = 10.0

NOT_SENT: Final = frozenset({Delivery.RATE_LIMITED, Delivery.REFUSED, Delivery.NOT_CONFIGURED})
"""The answers after which no email can have gone. A lost answer (`UNAVAILABLE`) is not one."""


class Act(StrEnum):
    """What an operator did. Stored as text (`AccountAction.action`)."""

    SUSPENDED = "suspended"
    CLOSED = "closed"
    REOPENED = "reopened"


class UnknownAccountError(LookupError):
    """No account has this id, or the person has deleted it."""


class ActConflictError(ValueError):
    """The act does not fit how the account stands: a closed account cannot be suspended, and one
    already shut out keeps the reason the person was given."""


@dataclass(frozen=True, slots=True)
class Outcome:
    """What an act did, and how the account stands after it."""

    changed: bool
    """Whether an act was recorded. False when the account already stood that way."""

    emailed: bool
    """Whether the person has been told. If not, sending the same act again tries the email."""


@dataclass(frozen=True, slots=True)
class History:
    suspended_at: datetime | None
    closed_at: datetime | None
    acts: tuple[AccountAction, ...]
    """Newest first."""


# ------------------------------------------------------------------------------ the words ---

SUBJECTS: Final[dict[Act, LocalisedText]] = {
    Act.SUSPENDED: LocalisedText(
        en="Your Eulen account is suspended", ar="تم إيقاف حسابك في Eulen مؤقتًا"
    ),
    Act.CLOSED: LocalisedText(en="Your Eulen account is closed", ar="تم إغلاق حسابك في Eulen"),
    Act.REOPENED: LocalisedText(
        en="Your Eulen account is open again", ar="تمت إعادة فتح حسابك في Eulen"
    ),
}

WHY: Final = LocalisedText(en="Why: {reason}", ar="السبب: {reason}")

MEANING: Final[dict[Act, LocalisedText]] = {
    Act.SUSPENDED: LocalisedText(
        en=(
            "You can't use your account while it's suspended. Nothing in it has been deleted. "
            "You can still cancel a paid plan or delete the account."
        ),
        ar=(
            "لا يمكنك استخدام حسابك ما دام موقوفًا. لم يُحذف أي شيء منه. "
            "ما زال بإمكانك إلغاء خطة مدفوعة أو حذف الحساب."
        ),
    ),
    Act.CLOSED: LocalisedText(
        en=(
            "You can't use this account any more. If you had a paid plan, it won't renew. What "
            "you paid for the current period isn't refunded, except where the law gives you a "
            "right to it. You can still delete the account."
        ),
        ar=(
            "لم يعد بإمكانك استخدام هذا الحساب. إن كانت لديك خطة مدفوعة فلن تتجدد. ولا يُردّ ما "
            "دفعته عن الفترة الحالية، إلا إذا منحك القانون الحق في ذلك. وما زال بإمكانك حذف الحساب."
        ),
    ),
    Act.REOPENED: LocalisedText(
        en=(
            "A person looked at it again, and you can use your account as before. If you had a "
            "paid plan, check it in Settings: closing an account stops its plan from renewing."
        ),
        ar=(
            "راجع شخص الأمر من جديد، ويمكنك استخدام حسابك كما كان. إن كانت لديك خطة مدفوعة "
            "فتحقق منها في الإعدادات، لأن إغلاق الحساب يوقف تجدد خطته."
        ),
    ),
}

REVIEW: Final = LocalisedText(
    en="If you think this is a mistake, write to {support} and a person will look at it again.",
    ar="إذا كنت ترى أن هذا خطأ، فاكتب إلى {support} وسينظر شخص في الأمر من جديد.",
)
QUESTIONS: Final = LocalisedText(
    en="If you have a question, write to {support}.",
    ar="إذا كان لديك سؤال، فاكتب إلى {support}.",
)


def message(act: AccountAction, *, address: str, language: Language) -> DesignedMessage:
    """The email about one act, in the account's language."""
    kind = Act(act.action)
    reason = act.reason_ar if language is Language.AR else act.reason_en
    paragraphs = [Sentence(MEANING[kind].resolve(language))]
    if reason is not None:
        paragraphs.insert(0, Sentence(WHY.resolve(language), {"reason": Isolated(reason, "auto")}))
    footer = QUESTIONS if kind is Act.REOPENED else REVIEW
    subject = SUBJECTS[kind].resolve(language)
    rendered = render(
        Email(
            subject=subject,
            heading=Sentence(subject),
            paragraphs=tuple(paragraphs),
            footer=Sentence(footer.resolve(language), {"support": Isolated(SUPPORT, "ltr")}),
        ),
        language,
    )
    return DesignedMessage(
        to=address,
        subject=rendered.subject,
        html=rendered.html,
        text=rendered.text,
        inline_images=(APP_ICON,),
        idempotency_key=f"eulen-account-action/{act.id}",
    )


# ------------------------------------------------------------------------------- the acts ---


async def admitted(session: AsyncSession, user_id: uuid.UUID) -> bool:
    """Whether the account may be used now: neither shut out by an operator nor deleted.

    A request is told so as it authenticates. This is for what outlives one: an open stream, and
    queued work that has not started.
    """
    user = await session.get(User, user_id)
    return user is not None and user.deleted_at is None and not user.is_shut_out


def _stands(user: User) -> Act:
    if user.closed_at is not None:
        return Act.CLOSED
    return Act.SUSPENDED if user.suspended_at is not None else Act.REOPENED


def _another_reason(standing: AccountAction | None, reason: LocalisedText | None) -> bool:
    return (
        standing is not None
        and reason is not None
        and (standing.reason_en, standing.reason_ar) != (reason.en, reason.ar)
    )


async def act(
    database: Database,
    mailer: AccountMailer,
    *,
    user_id: uuid.UUID,
    action: Act,
    reason: LocalisedText | None,
    operator: str,
    evidence: str,
    at: datetime,
) -> Outcome:
    """Suspend, close or reopen an account, record it, and tell the person.

    `reason` is what the person reads, and is required to shut an account out. The email goes once
    the act has committed. One that could not be sent leaves the act standing with
    `emailed = False`, and the same act sent again only tries the email. Sent again with another
    reason, it is recorded and emailed as a new act where the person cannot have been given the
    first one. Where they were, or may have been, it is refused: they would hold two reasons.
    """
    if not operator.strip() or not evidence.strip():
        raise ValueError("an operator act names the operator and the evidence they relied on")
    if (reason is None) != (action is Act.REOPENED):
        raise ValueError("a reason is given when an account is shut out, and only then")
    async with database.session() as session:
        found = await session.execute(
            select(User)
            .where(User.id == user_id, User.deleted_at.is_(None))
            .with_for_update(key_share=True)
        )
        user = found.scalar_one_or_none()
        if user is None:
            raise UnknownAccountError(str(user_id))
        stands = _stands(user)
        if stands is Act.CLOSED and action is Act.SUSPENDED:
            raise ActConflictError("the account is closed; reopen it first")
        latest = await session.scalars(
            select(AccountAction)
            .where(AccountAction.user_id == user_id)
            .order_by(AccountAction.at.desc())
            .limit(1)
        )
        standing = latest.first()
        moves = stands is not action
        corrects = not moves and _another_reason(standing, reason)
        if standing is not None and corrects:
            if standing.emailed_at is not None:
                raise ActConflictError(
                    "the person was given another reason; send that one, or reopen it first"
                )
            if standing.emails_unanswered:
                raise ActConflictError(
                    "another reason is on record, and nobody knows whether its email went: the "
                    "mail provider's answer was lost, or has not come yet. Send that reason again "
                    "to settle it, or reopen the account first"
                )
        if moves or corrects:
            if moves:
                user.suspended_at = at if action is Act.SUSPENDED else None
                user.closed_at = at if action is Act.CLOSED else None
            row = AccountAction(
                user_id=user_id,
                action=action.value,
                reason_en=reason.en if reason is not None else None,
                reason_ar=reason.ar if reason is not None else None,
                operator=operator.strip(),
                evidence=evidence.strip(),
                at=at,
                emails_unanswered=1,
            )
            session.add(row)
            await session.flush()
            # What Stripe was asked under the earlier standing says nothing of this one: a plan
            # can have been set to renew since, so a closure asks again (`billing.departures`).
            await session.execute(
                update(Subscription)
                .where(Subscription.user_id == user_id)
                .values(departure_end_requested_for=None)
            )
        else:
            if standing is None or standing.emailed_at is not None:
                # Already open and never otherwise, or already told.
                return Outcome(changed=False, emailed=standing is not None)
            row = standing
            await session.execute(
                update(AccountAction)
                .where(AccountAction.id == row.id)
                .values(emails_unanswered=AccountAction.emails_unanswered + 1)
                .execution_options(synchronize_session=False)
            )
        address, language = user.email, user.preferred_language
        session.expunge(row)
    changed = moves or corrects
    if changed:
        logger.info(
            "An operator changed whether an account may be used",
            extra={
                "user_id": str(user_id),
                "account_action": action.value,
                "operator": operator.strip(),
            },
        )
    outcome = await mailer.send_designed(
        message(row, address=address, language=language), timeout=SEND_TIMEOUT_SECONDS
    )
    sent = outcome is Delivery.SENT
    if sent or outcome in NOT_SENT:
        # Only this attempt is settled. Another may have been made meanwhile, by the same act sent
        # twice, and what became of that one stands.
        settled = update(AccountAction).where(AccountAction.id == row.id)
        settled = settled.values(emails_unanswered=AccountAction.emails_unanswered - 1)
        if sent:
            settled = settled.values(emailed_at=func.coalesce(AccountAction.emailed_at, at))
        async with database.session() as session:
            await session.execute(settled)
    return Outcome(changed=changed, emailed=sent)


async def history(database: Database, user_id: uuid.UUID) -> History:
    """How an account stands and every act on it, for an account its owner has not deleted."""
    async with database.session() as session:
        user = await session.get(User, user_id)
        if user is None or user.deleted_at is not None:
            raise UnknownAccountError(str(user_id))
        acts = await session.scalars(
            select(AccountAction)
            .where(AccountAction.user_id == user_id)
            .order_by(AccountAction.at.desc())
        )
        found = History(
            suspended_at=user.suspended_at, closed_at=user.closed_at, acts=tuple(acts.all())
        )
        session.expunge_all()
    return found


__all__ = [
    "SUPPORT",
    "Act",
    "ActConflictError",
    "History",
    "Outcome",
    "UnknownAccountError",
    "act",
    "admitted",
    "history",
    "message",
]
