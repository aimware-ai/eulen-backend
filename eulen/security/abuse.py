"""Device-signal correlation and §6.3's escalation ladder.

**Server-side signal correlation, with a client-provided device signal as one input.**
Four inputs are recorded per signup and per suspicious event: a hashed client device
signal, a hashed IP, the resolved ASN, and coarse request-header entropy. Two
correlations run over them — distinct accounts sharing one device signal in a window,
and accounts created from one ASN in a window — and each escalates through a Turnstile
challenge, then a soft block, then an `abuse.flag_raised` event (§6.3).

**Stated honestly, because §21's threat model demands it: an open-source fingerprint is
evadable by a determined attacker.** It is adopted because the real target is scripted,
cheap, high-volume free-tier abuse, where an evadable signal still raises attacker cost
meaningfully, and because a commercial fingerprinting vendor is a per-MAU cost that
cannot be justified before any abuse has been measured. A commercial service is the
named escalation path, and the signal is produced behind `RequestFingerprint` so
swapping the producer changes this module and nothing else.

**Three implementation facts worth stating rather than discovering:**

- **The ASN is edge-supplied, and null when the edge does not supply it.** Resolving an
  address to an ASN needs either a licensed dataset or an edge that already did the
  work; Eulen provisions neither at this phase. An unknown ASN is stored as null and the
  ASN rung simply does not fire — the same "configuration is not availability" honesty
  §32.44 applies everywhere else, rather than a fabricated value.
- **The hashes are pseudonymisation, not secrecy.** A plain SHA-256 of an IPv4 address
  is brute-forceable, and saying so is more useful than implying otherwise: what the
  hashing buys is that a database dump carries no directly usable addresses and that
  nothing downstream can accidentally treat the column as one. A keyed hash is the
  escalation if the threat model changes, and it needs a secret this phase does not
  provision.
- **Thresholds are configuration with documented defaults.** §6.3 names `N` and `M` and
  numbers neither, so `config/base.py` holds both plus the window, and the tests assert
  behaviour at the boundary rather than against a literal.

**A soft block refuses to provision product state; it never deletes anything.** The
account exists at the identity provider either way — this backend does not host signup
(§5.2) — so the block is Eulen declining to create the `users` row and everything that
hangs off it, which is reversible by raising the threshold or clearing the correlation.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from typing import Final

from sqlalchemy import ForeignKey, Integer, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base

logger = logging.getLogger(__name__)

DEVICE_SIGNAL_HEADER: Final = "X-Device-Signal"
"""Header carrying the client's device signal — an open-source FingerprintJS visitor id
(§6.3). Absent for any client that does not send one, which is a supported state."""

ASN_HEADER: Final = "CF-ASN"
"""Header carrying the ASN the edge resolved for this request.

Cloudflare's name for it today. Named as a constant rather than read from configuration
because it is a property of the edge in front of this service, not of an environment —
and because a wrong value here must be a code change someone reviews, not a variable
someone sets. A request arriving with no edge in front of it carries no such header, and
the ASN is then unknown.
"""

FORWARDED_FOR_HEADER: Final = "X-Forwarded-For"
"""Header carrying the originating address through a proxy.

**Read from the right, never from the left, and only behind a trusted proxy.** Each hop
appends to this header rather than replacing it, so the left-most entry is whatever the
client chose to send — a value a caller controls completely. What is real is the
right-hand end: the last trusted hop appended the address it saw, so walking back and
stopping at the first address that is not itself a trusted proxy yields the client even
when the client prepended entries of its own.

That makes this readable for more than correlation, which it was not before: the
redemption limiter keys a bucket on the address, so the header is an input to a control
an attacker would want to evade (§6.4). `trusted_proxy_networks` is what bounds it, and
an address this service cannot attribute is treated as unattributable rather than being
guessed at.
"""

_HEADER_PROFILE: Final = ("user-agent", "accept-language", "accept-encoding", "accept")
"""Headers whose presence and values form §6.3's "coarse request-header entropy".

Four, and deliberately coarse. A real browser sends all four with values that vary
across installations; a scripted client typically sends one or none, and identical
values across every account it creates. Hashing them together yields a signal that
distinguishes fleets of scripts without recording anything about a person.
"""


class AbuseSignal(StrEnum):
    """The `signal` value carried by an `abuse.flag_raised` event (§23.2)."""

    CAPTCHA_FAILED = "captcha_failed"
    """§6.1: server-side Turnstile verification failed at a checkpoint."""

    DEVICE_FINGERPRINT_REUSE = "device_fingerprint_reuse"
    """§6.3: a correlation threshold escalated to a soft block."""

    EMAIL_VERIFICATION_FAILED = "email_verification_failed"
    """§5.1: the address's domain is on the maintained disposable list.

    §5.1 requires this to be an abuse signal and names no value for it. Track A's contract
    names four and no other (§23.2), and a disposable address is an email that failed the
    signup's check on it, so it is reported as the contract's `email_verification_failed`
    (founder, 2026-11-16) — with `DISPOSABLE_DOMAIN` as the event's `detail`, so the reason is
    not lost. It was `disposable_email`, a value outside the contract, until then.
    """


DISPOSABLE_DOMAIN: Final = "disposable_domain"
"""The `detail` an `email_verification_failed` signal carries when the cause was §5.1's
disposable-domain list — the only cause Eulen raises it for."""


class EscalationRung(StrEnum):
    """§6.3's ladder, as three states.

    Ordered by severity, and evaluated by taking the highest rung any correlation
    reaches — an actor over the device threshold and under the ASN one is escalated on
    the device signal, not averaged down by the other.
    """

    CLEAR = "clear"
    """Nothing correlated. The ordinary path, and the one almost every student takes."""

    CHALLENGE = "challenge"
    """A threshold was crossed: the request must carry a verified Turnstile token."""

    SOFT_BLOCK = "soft_block"
    """The block threshold was crossed: product state is not provisioned, and an
    `abuse.flag_raised` event is emitted."""


def hash_signal(value: str) -> str:
    """Pseudonymise one signal value. See the module docstring on what this does and
    does not buy."""
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class RequestFingerprint:
    """The four inputs §6.3 records, extracted from one request.

    A value object rather than a request-shaped argument, so the correlation logic below
    is testable without an HTTP layer and so replacing the fingerprint producer — the
    named commercial escalation path — changes only how this is built.
    """

    signal_hash: str | None
    """The hashed client device signal, or `None` when the client sent none."""

    ip_hash: str
    """The hashed client address. Always present: a request always has a peer."""

    asn: str | None
    """The edge-resolved ASN, or `None` when no edge supplied one."""

    header_hash: str
    """A hash of §6.3's coarse request-header entropy."""


class DeviceSignal(Base):
    """One correlated observation of a device, an address and an account (§6.3).

    **`observed_user_id`, not `user_id`.** §4.2's convention is that a `user_id` column
    is non-null and indexed, and this column is nullable by §4.2's own description of
    this table — a soft-blocked signup has no account. A table that cannot honour the
    convention must not use the name that claims it does, which is the same decision
    `due_work.owner_user_id` records.

    One row per distinct `(signal_hash, ip_hash, observed_user_id)`, with `count` and
    `last_seen` advancing on each further observation. That grain is what the two
    correlations need: distinct accounts per device signal, and distinct accounts per
    ASN, are both `COUNT(DISTINCT observed_user_id)` over this table.
    """

    __tablename__ = "device_signals"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    observed_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", name="fk_device_signals_observed_user_id_users"),
        default=None,
        index=True,
    )
    """The account this observation was attributed to, or null for one that was blocked
    before an account existed. Indexed because an abuse investigation starts from an
    account as often as it starts from a signal."""

    signal_hash: Mapped[str | None] = mapped_column(default=None, index=True)
    """The hashed client device signal, or null.

    Nullable, which §4.2's column list does not mark: the signal is client-provided
    (§6.3) and a client that sends none must still have its address and headers
    recorded. Storing a fabricated value instead would put something in this column that
    looks like a device fingerprint and is not.

    Indexed: it is the device correlation's whole predicate.
    """

    ip_hash: Mapped[str] = mapped_column(nullable=False)
    """The hashed client address."""

    asn: Mapped[str | None] = mapped_column(default=None, index=True)
    """The edge-resolved ASN, or null when unknown. Indexed for the ASN correlation."""

    header_hash: Mapped[str] = mapped_column(nullable=False)
    """§6.3's coarse request-header entropy, hashed."""

    first_seen: Mapped[datetime] = mapped_column(nullable=False)
    last_seen: Mapped[datetime] = mapped_column(index=True, nullable=False)
    """Indexed: every correlation is windowed, so this is half of every predicate."""

    count: Mapped[int] = mapped_column(Integer, server_default=text("1"), nullable=False)
    """Observations of this exact combination."""


@dataclass(frozen=True, slots=True)
class CorrelationThresholds:
    """§6.3's thresholds and window, resolved from configuration.

    Grouped into one object so the ladder is evaluated against a coherent set rather
    than against four separately-passed integers that a caller could mismatch.
    """

    window: timedelta
    device_challenge: int
    device_block: int
    asn_challenge: int
    asn_block: int


@dataclass(frozen=True, slots=True)
class Correlation:
    """What the two counts came back as, and the rung they reach."""

    accounts_on_device: int
    accounts_on_asn: int
    rung: EscalationRung


def _rung(count: int, challenge: int, block: int) -> EscalationRung:
    if count >= block:
        return EscalationRung.SOFT_BLOCK
    if count >= challenge:
        return EscalationRung.CHALLENGE
    return EscalationRung.CLEAR


_SEVERITY: Final[dict[EscalationRung, int]] = {
    EscalationRung.CLEAR: 0,
    EscalationRung.CHALLENGE: 1,
    EscalationRung.SOFT_BLOCK: 2,
}


class DeviceSignalRepository:
    """Reads and writes `device_signals` within a caller-supplied session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        fingerprint: RequestFingerprint,
        now: datetime,
        *,
        user_id: uuid.UUID | None = None,
    ) -> DeviceSignal:
        """Record one observation, advancing an existing row rather than duplicating it.

        A read-then-write rather than an upsert, because the row's natural key contains
        two nullable columns and Postgres treats nulls as distinct in a unique
        constraint — so an `ON CONFLICT` target would silently not match exactly the
        rows this needs to match. A concurrent duplicate is harmless here and the
        correlations say why: both count *distinct accounts*, which two rows for one
        account do not change.
        """
        existing = await self._session.scalar(
            select(DeviceSignal)
            .where(DeviceSignal.signal_hash.is_not_distinct_from(fingerprint.signal_hash))
            .where(DeviceSignal.ip_hash == fingerprint.ip_hash)
            .where(DeviceSignal.observed_user_id.is_not_distinct_from(user_id))
            .limit(1)
        )
        if existing is not None:
            existing.last_seen = now
            existing.count += 1
            if existing.asn is None and fingerprint.asn is not None:
                existing.asn = fingerprint.asn
            await self._session.flush()
            return existing

        signal = DeviceSignal(
            observed_user_id=user_id,
            signal_hash=fingerprint.signal_hash,
            ip_hash=fingerprint.ip_hash,
            asn=fingerprint.asn,
            header_hash=fingerprint.header_hash,
            first_seen=now,
            last_seen=now,
            count=1,
        )
        self._session.add(signal)
        await self._session.flush()
        return signal

    async def _distinct_accounts(
        self, column: Mapped[str | None], value: str, since: datetime
    ) -> int:
        return int(
            await self._session.scalar(
                select(func.count(func.distinct(DeviceSignal.observed_user_id)))
                .where(column == value)
                .where(DeviceSignal.observed_user_id.is_not(None))
                .where(DeviceSignal.last_seen >= since)
            )
            or 0
        )

    async def correlate(
        self,
        fingerprint: RequestFingerprint,
        thresholds: CorrelationThresholds,
        now: datetime,
    ) -> Correlation:
        """Count both correlations over the window and resolve the ladder rung.

        An absent device signal or an unknown ASN contributes zero rather than being
        treated as a match: correlating every signal-less client with every other one
        would make the strongest rung fire on the most ordinary state there is.
        """
        since = now - thresholds.window
        on_device = (
            await self._distinct_accounts(DeviceSignal.signal_hash, fingerprint.signal_hash, since)
            if fingerprint.signal_hash is not None
            else 0
        )
        on_asn = (
            await self._distinct_accounts(DeviceSignal.asn, fingerprint.asn, since)
            if fingerprint.asn is not None
            else 0
        )

        rung = max(
            _rung(on_device, thresholds.device_challenge, thresholds.device_block),
            _rung(on_asn, thresholds.asn_challenge, thresholds.asn_block),
            key=lambda candidate: _SEVERITY[candidate],
        )
        if rung is not EscalationRung.CLEAR:
            logger.warning(
                "Abuse correlation escalated",
                extra={
                    "escalation_rung": rung.value,
                    "accounts_on_device": on_device,
                    "accounts_on_asn": on_asn,
                },
            )
        return Correlation(accounts_on_device=on_device, accounts_on_asn=on_asn, rung=rung)


type Address = IPv4Address | IPv6Address
type Network = IPv4Network | IPv6Network
"""The address and network shapes `ipaddress` produces, named once for the signatures here.

They match what `trusted_proxy_networks` holds: pydantic parses each configured entry into
an `IPv4Network` or `IPv6Network`.
"""


def _parse(value: str) -> Address | None:
    try:
        return ip_address(value.strip())
    except ValueError:
        return None


def _within(address: Address, networks: Sequence[Network]) -> bool:
    return any(address in network for network in networks)


def client_address(
    headers: dict[str, str],
    client_host: str | None,
    *,
    trusted_networks: Sequence[Network],
) -> str:
    """The address this request came from, as far as it can honestly be known.

    **The peer decides whether the forwarding header is believed at all.** When the socket
    peer is not a trusted proxy — the ordinary case both in development and behind no
    proxy — the peer *is* the client, and `X-Forwarded-For` is simply a claim the client
    made about itself. Reading it there is what let a caller pick its own address and walk
    through a per-address throttle (§6.4), so it is not read.

    **Behind a trusted proxy the header is read from the right.** Each hop appends rather
    than replaces, so everything to the left of the last real hop is client-supplied. The
    walk therefore runs right to left, skipping addresses that are themselves trusted
    proxies, and returns the first address that is not one — the client, as the nearest
    trusted hop saw it, with any entries the client prepended sitting to its left and
    ignored.

    Returning the peer when nothing untrusted was found is deliberate: that address is the
    proxy, so it is reported as what it is rather than dressed up as a client. The same is
    true of a malformed entry — a hop that cannot be parsed means the chain cannot be
    reconstructed, so the walk stops rather than trusting the remainder.

    An empty string means there is no peer at all, which is not a state an ASGI server
    produces but is one this returns rather than fabricating an address for.
    """
    peer = _parse(client_host or "")
    if peer is None:
        return ""
    if not _within(peer, trusted_networks):
        return str(peer)
    for entry in reversed(headers.get(FORWARDED_FOR_HEADER.lower(), "").split(",")):
        hop = _parse(entry)
        if hop is None:
            break
        if not _within(hop, trusted_networks):
            return str(hop)
    return str(peer)


def attributable_address(
    headers: dict[str, str], client_host: str | None, *, trusted_networks: Sequence[Network]
) -> str | None:
    """The client's address when this service can attribute the request to one, else `None`.

    The one question every caller that would *act* on an address actually has. A proxy's
    address is not a client's: keying a throttle on it makes every student behind that
    proxy share one allowance, and passing it to a challenge as the client's address asks
    a question about the wrong party. `None` says "not known", which is a state each
    caller can handle honestly — skip the bucket, omit the field — where a substituted
    value would silently be wrong (see `client_address` for how one is resolved).
    """
    address = client_address(headers, client_host, trusted_networks=trusted_networks)
    parsed = _parse(address)
    # Unparseable, which is how the no-peer case arrives, is as unattributable as a proxy.
    if parsed is None or _within(parsed, trusted_networks):
        return None
    return address


def fingerprint_from(
    headers: dict[str, str],
    client_host: str | None,
    *,
    trusted_networks: Sequence[Network],
) -> RequestFingerprint:
    """Build §6.3's four inputs from one request's headers and peer address.

    `headers` is expected lower-cased, which is what every ASGI server produces and what
    Starlette's own header mapping normalises to. `trusted_networks` is passed rather than
    read from settings here so this module stays free of configuration and the resolution
    rule above is testable as the pure function it is.
    """
    address = client_address(headers, client_host, trusted_networks=trusted_networks)

    device = headers.get(DEVICE_SIGNAL_HEADER.lower(), "").strip()
    asn = headers.get(ASN_HEADER.lower(), "").strip()
    profile = "\n".join(f"{name}={headers.get(name, '')}" for name in _HEADER_PROFILE)

    return RequestFingerprint(
        signal_hash=hash_signal(device) if device else None,
        ip_hash=hash_signal(address),
        asn=asn or None,
        header_hash=hash_signal(profile),
    )
