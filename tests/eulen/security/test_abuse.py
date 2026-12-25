"""§6.3's device-signal correlation and its escalation ladder.

Every assertion here is written against the *boundary* of a threshold rather than
against a literal, because §6.3 names `N` and `M` and numbers neither — the values live
in `config/base.py` as documented defaults so that post-launch tuning against measured
abuse is a configuration change. A test asserting "three accounts triggers a challenge"
would make the number a fact about the code rather than about the deployment.

The end-to-end half — a correlated signup meeting the real ladder through the real
authorization dependency, and the `abuse.flag_raised` event that comes out — lives in
`tests/eulen/security/test_signup_ladder.py`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from ipaddress import ip_network

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from eulen.accounts.models import User
from eulen.security.abuse import (
    ASN_HEADER,
    DEVICE_SIGNAL_HEADER,
    AbuseSignal,
    CorrelationThresholds,
    DeviceSignal,
    DeviceSignalRepository,
    EscalationRung,
    RequestFingerprint,
    attributable_address,
    client_address,
    fingerprint_from,
    hash_signal,
)

TRUSTED = (ip_network("10.0.0.0/8"), ip_network("192.168.0.0/16"), ip_network("127.0.0.0/8"))
"""The proxies this test's deployment trusts — a private space, like the default.

Stated here rather than read from settings for the same reason the thresholds are: what
these tests describe is the *rule*, and a rule that only holds for one configured set of
networks is not the rule. `198.51.100.0/24` and `203.0.113.0/24` are outside it, and are
RFC 5737's documentation ranges — addresses that are real enough to parse and unroutable
enough to be obviously synthetic.
"""

THRESHOLDS = CorrelationThresholds(
    window=timedelta(hours=24),
    device_challenge=3,
    device_block=6,
    asn_challenge=25,
    asn_block=50,
)
"""One coherent set, matching `config/base.py`'s documented defaults.

Constructed here rather than read from settings so the tests below assert the *ladder*,
not the numbers: change the defaults and these still describe the behaviour correctly,
because every case is written relative to a threshold rather than to a value.
"""


def _fingerprint(
    *, device: str | None = "device-a", ip: str = "10.0.0.1", asn: str | None = None
) -> RequestFingerprint:
    return RequestFingerprint(
        signal_hash=hash_signal(device) if device is not None else None,
        ip_hash=hash_signal(ip),
        asn=asn,
        header_hash=hash_signal("headers"),
    )


async def _accounts_sharing(
    session: AsyncSession,
    count: int,
    *,
    device: str | None = "device-a",
    asn: str | None = None,
    seen_at: datetime | None = None,
) -> None:
    """Record `count` distinct accounts observed behind one device signal or ASN."""
    now = seen_at if seen_at is not None else datetime.now(UTC)
    repository = DeviceSignalRepository(session)
    for index in range(count):
        user = User(id=uuid.uuid4(), email=f"student{index}@example.com")
        session.add(user)
        await session.flush()
        await repository.record(
            _fingerprint(device=device, ip=f"10.0.0.{index}", asn=asn), now, user_id=user.id
        )


# --------------------------------------------------------------- the fingerprint ---


def test_the_four_inputs_are_extracted_from_one_request() -> None:
    """§6.3 records four things per signup: a hashed device signal, a hashed IP, the
    resolved ASN, and coarse request-header entropy."""
    fingerprint = fingerprint_from(
        Headers(
            {
                DEVICE_SIGNAL_HEADER: "visitor-1",
                ASN_HEADER: "AS8376",
                "X-Forwarded-For": "203.0.113.7, 10.0.0.1",
                "User-Agent": "Mozilla/5.0",
                "Accept-Language": "ar-JO,ar;q=0.9",
            }
        ),
        "10.0.0.1",
        trusted_networks=TRUSTED,
    )

    assert fingerprint.signal_hash == hash_signal("visitor-1")
    assert fingerprint.ip_hash == hash_signal("203.0.113.7")
    assert fingerprint.asn == "AS8376"
    assert fingerprint.header_hash != hash_signal("")


def test_each_hop_appends_so_the_client_is_the_last_untrusted_entry() -> None:
    """The header grows leftwards as it passes through the chain, and every entry left of
    the last real hop is client-supplied. Behind Railway the socket peer *is* the proxy,
    so the walk starts at the right and steps over the proxies it recognises."""
    headers = Headers({"X-Forwarded-For": "203.0.113.7, 10.0.0.1"})

    assert client_address(headers, "10.0.0.1", trusted_networks=TRUSTED) == "203.0.113.7"


def test_a_hop_that_adds_a_line_of_its_own_is_read_after_the_client_s() -> None:
    """A repeated header is one list in order, so a proxy may append by adding a line. Reading the
    first line alone would read only what the client wrote."""
    headers = Headers(
        raw=[(b"x-forwarded-for", b"1.2.3.4"), (b"x-forwarded-for", b"203.0.113.7, 10.0.0.1")]
    )

    assert client_address(headers, "10.0.0.1", trusted_networks=TRUSTED) == "203.0.113.7"


def test_an_entry_the_client_prepended_is_not_believed() -> None:
    """The spoof this exists for: a client writing its own `X-Forwarded-For` ahead of the
    address the proxy appended. Reading left to right would make that value the client's
    identity, and every throttle keyed on it would be the client's to choose."""
    headers = Headers({"X-Forwarded-For": "1.2.3.4, 203.0.113.7"})

    assert client_address(headers, "10.0.0.1", trusted_networks=TRUSTED) == "203.0.113.7"


def test_the_forwarding_header_is_ignored_when_nothing_trusted_is_in_front() -> None:
    """No proxy is a supported deployment, and there the peer *is* the client. Believing a
    header the client wrote to itself would let it name its own address."""
    headers = Headers({"X-Forwarded-For": "203.0.113.7"})

    assert client_address(headers, "198.51.100.4", trusted_networks=TRUSTED) == "198.51.100.4"


def test_a_malformed_chain_is_not_read_past() -> None:
    """An entry that is not an address means the chain cannot be reconstructed, so the
    walk stops rather than trusting whatever sits to its left."""
    headers = Headers({"X-Forwarded-For": "203.0.113.7, not-an-address, 10.0.0.1"})

    assert client_address(headers, "10.0.0.1", trusted_networks=TRUSTED) == "10.0.0.1"


def test_the_socket_peer_is_the_fallback() -> None:
    assert client_address(Headers(), "198.51.100.4", trusted_networks=TRUSTED) == "198.51.100.4"


@pytest.mark.parametrize(
    ("chain", "client"),
    [(None, None), ("10.0.0.9", None), ("203.0.113.7, 10.0.0.1", "203.0.113.7")],
)
def test_a_proxy_is_never_reported_as_a_client(chain: str | None, client: str | None) -> None:
    """`None` is the only honest answer when the walk finds nothing but proxies: keying a
    bucket on the proxy's address would let one caller spend everybody's allowance."""
    headers = Headers({} if chain is None else {"X-Forwarded-For": chain})

    assert attributable_address(headers, "10.0.0.1", trusted_networks=TRUSTED) == client


def test_attribution_follows_the_configured_networks_not_the_address_class() -> None:
    """A private address this deployment does not trust is a client, not a proxy. The rule
    is about which proxies are ours, never about which ranges look internal — an operator
    who fronts the service with a proxy in some other range declares it."""
    assert attributable_address(Headers(), "172.16.5.4", trusted_networks=TRUSTED) == "172.16.5.4"


def test_a_client_that_sends_no_device_signal_still_produces_a_fingerprint() -> None:
    """A supported state, not a degraded one. The signal is client-provided (§6.3), and
    fabricating one would put something in the column that looks like a device
    fingerprint and is not."""
    fingerprint = fingerprint_from(
        Headers({"User-Agent": "curl/8"}), "203.0.113.9", trusted_networks=TRUSTED
    )

    assert fingerprint.signal_hash is None
    assert fingerprint.ip_hash == hash_signal("203.0.113.9")


def test_an_edge_that_supplies_no_asn_leaves_it_unknown() -> None:
    """Resolving an address to an ASN needs a licensed dataset or an edge that already
    did it, and this phase provisions neither. Unknown is stored as null and the ASN
    rung does not fire — configuration is not availability (§32.44)."""
    assert fingerprint_from(Headers(), "203.0.113.9", trusted_networks=TRUSTED).asn is None


def test_header_entropy_distinguishes_a_browser_from_a_script() -> None:
    """The point of the coarse header profile: a real browser sends four headers with
    varying values, a scripted client sends one or none, identically every time."""
    browser = fingerprint_from(
        Headers(
            {
                "User-Agent": "Mozilla/5.0",
                "Accept-Language": "ar-JO",
                "Accept-Encoding": "gzip",
                "Accept": "text/html",
            }
        ),
        "1.1.1.1",
        trusted_networks=TRUSTED,
    )
    script = fingerprint_from(
        Headers({"User-Agent": "python-httpx/2"}), "1.1.1.1", trusted_networks=TRUSTED
    )

    assert browser.header_hash != script.header_hash


def test_hashing_is_stable_and_whitespace_insensitive() -> None:
    assert hash_signal(" visitor-1 ") == hash_signal("visitor-1")
    assert hash_signal("a") != hash_signal("b")


def test_a_hashed_value_does_not_contain_the_original() -> None:
    """Pseudonymisation, not secrecy — see the module docstring on what that buys. What
    it does buy is that a database dump carries no directly usable addresses."""
    assert "203.0.113.7" not in hash_signal("203.0.113.7")


# ------------------------------------------------------------------- the recording ---


async def test_an_observation_is_recorded_once_and_then_counted(
    session: AsyncSession,
) -> None:
    """`first_seen`, `last_seen` and `count` are what make one row a history rather than
    a duplicate."""
    user = User(id=uuid.uuid4(), email="student@example.com")
    session.add(user)
    await session.flush()

    repository = DeviceSignalRepository(session)
    first = datetime.now(UTC)
    await repository.record(_fingerprint(), first, user_id=user.id)
    later = first + timedelta(minutes=5)
    await repository.record(_fingerprint(), later, user_id=user.id)

    rows = (await session.execute(select(DeviceSignal))).scalars().all()
    assert len(rows) == 1
    assert rows[0].count == 2
    assert rows[0].first_seen == first
    assert rows[0].last_seen == later


async def test_a_refused_signup_is_recorded_with_no_account(session: AsyncSession) -> None:
    """The reason `observed_user_id` is nullable: a refused signup that left no trace
    would make the very next attempt from the same device look like a first one, and the
    ladder would never escalate past its first rung."""
    await DeviceSignalRepository(session).record(_fingerprint(), datetime.now(UTC))

    row = (await session.execute(select(DeviceSignal))).scalars().one()
    assert row.observed_user_id is None


async def test_a_later_observation_fills_in_a_previously_unknown_asn(
    session: AsyncSession,
) -> None:
    """An edge added in front of the service must not leave every existing row blind."""
    user = User(id=uuid.uuid4(), email="student@example.com")
    session.add(user)
    await session.flush()

    repository = DeviceSignalRepository(session)
    now = datetime.now(UTC)
    await repository.record(_fingerprint(asn=None), now, user_id=user.id)
    await repository.record(_fingerprint(asn="AS8376"), now, user_id=user.id)

    row = (await session.execute(select(DeviceSignal))).scalars().one()
    assert row.asn == "AS8376"


# ---------------------------------------------------------------------- the ladder ---


async def test_below_the_threshold_nothing_escalates(session: AsyncSession) -> None:
    """The ordinary path, and the one almost every student takes."""
    await _accounts_sharing(session, THRESHOLDS.device_challenge - 1)

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.rung is EscalationRung.CLEAR


async def test_at_the_device_threshold_a_challenge_fires(session: AsyncSession) -> None:
    """§6.3's first rung. A shared family or lab machine legitimately produces two
    accounts, and a challenge is unobtrusive enough (§12.5) that a false positive costs
    a student a moment rather than access."""
    await _accounts_sharing(session, THRESHOLDS.device_challenge)

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.rung is EscalationRung.CHALLENGE
    assert correlation.accounts_on_device == THRESHOLDS.device_challenge


async def test_at_the_block_threshold_the_soft_block_fires(session: AsyncSession) -> None:
    """§6.3's second rung. An actor that has answered or evaded a challenge and kept
    going is no longer plausibly a shared machine."""
    await _accounts_sharing(session, THRESHOLDS.device_block)

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.rung is EscalationRung.SOFT_BLOCK


async def test_the_asn_correlation_escalates_independently(session: AsyncSession) -> None:
    """One of §6.3's two correlations, on its own: a fleet rotating device signals
    behind one network is the case the device rung cannot see."""
    await _accounts_sharing(session, THRESHOLDS.asn_challenge, device=None, asn="AS8376")

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(device=None, asn="AS8376"), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.rung is EscalationRung.CHALLENGE
    assert correlation.accounts_on_asn == THRESHOLDS.asn_challenge


async def test_the_asn_threshold_is_far_above_a_campus_signup_rate(
    session: AsyncSession,
) -> None:
    """An ASN is a coarse unit — a whole institution or carrier sits behind one — so a
    threshold that fired on legitimate concurrent signups would challenge a lecture
    hall."""
    await _accounts_sharing(session, THRESHOLDS.asn_challenge - 1, device=None, asn="AS8376")

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(device=None, asn="AS8376"), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.rung is EscalationRung.CLEAR


async def test_the_highest_rung_any_correlation_reaches_wins(session: AsyncSession) -> None:
    """An actor over the device threshold and under the ASN one is escalated on the
    device signal, not averaged down by the other."""
    await _accounts_sharing(session, THRESHOLDS.device_block, asn="AS8376")

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(asn="AS8376"), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.accounts_on_asn < THRESHOLDS.asn_challenge
    assert correlation.rung is EscalationRung.SOFT_BLOCK


async def test_observations_outside_the_window_do_not_count(session: AsyncSession) -> None:
    """A window, not a lifetime total. A shared university computer accumulates accounts
    over a semester, and correlating those would block a lab rather than a script."""
    old = datetime.now(UTC) - THRESHOLDS.window - timedelta(hours=1)
    await _accounts_sharing(session, THRESHOLDS.device_block, seen_at=old)

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.rung is EscalationRung.CLEAR


async def test_a_signal_less_client_never_correlates_with_another(
    session: AsyncSession,
) -> None:
    """The most dangerous false positive available: correlating every client that sends
    no device signal with every other one would fire the strongest rung on the most
    ordinary state there is."""
    await _accounts_sharing(session, THRESHOLDS.device_block, device=None)

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(device=None), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.accounts_on_device == 0
    assert correlation.rung is EscalationRung.CLEAR


async def test_an_unknown_asn_never_correlates_with_another(session: AsyncSession) -> None:
    """The same property for the ASN half, and the reason a null is stored rather than a
    placeholder."""
    await _accounts_sharing(session, THRESHOLDS.asn_block, device=None, asn=None)

    correlation = await DeviceSignalRepository(session).correlate(
        _fingerprint(device=None, asn=None), THRESHOLDS, datetime.now(UTC)
    )

    assert correlation.accounts_on_asn == 0
    assert correlation.rung is EscalationRung.CLEAR


async def test_repeat_visits_by_one_account_do_not_escalate(session: AsyncSession) -> None:
    """The correlation counts *distinct accounts*, not observations. A student on one
    laptop signing in every day must never look like a fleet."""
    user = User(id=uuid.uuid4(), email="student@example.com")
    session.add(user)
    await session.flush()

    repository = DeviceSignalRepository(session)
    now = datetime.now(UTC)
    for day in range(THRESHOLDS.device_block * 2):
        await repository.record(
            _fingerprint(ip=f"10.0.0.{day}"), now - timedelta(minutes=day), user_id=user.id
        )

    correlation = await repository.correlate(_fingerprint(), THRESHOLDS, now)

    assert correlation.accounts_on_device == 1
    assert correlation.rung is EscalationRung.CLEAR


# --------------------------------------------------------------- the signal names ---


@pytest.mark.parametrize(
    ("signal", "value"),
    [
        (AbuseSignal.CAPTCHA_FAILED, "captcha_failed"),
        (AbuseSignal.DEVICE_FINGERPRINT_REUSE, "device_fingerprint_reuse"),
    ],
)
def test_the_documented_signal_values_are_used_verbatim(signal: AbuseSignal, value: str) -> None:
    """§6.1 and §6.3 name these two exactly. Track A owns the contract and Eulen
    implements it as published rather than negotiating it (§23.2), so a rename here is a
    contract break rather than a refactor."""
    assert signal.value == value
