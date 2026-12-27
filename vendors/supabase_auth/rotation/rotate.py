"""Rotate the Apple client secret and the JWT signing keys, and prove the rotation took.

`apply` is the whole operation, and its shape is what makes the second half of this brief true: a
rotation is not finished when a file is written, it is finished when the running identity provider
is *observed* to be serving the new material. So every step is followed by a check against the
live `/.well-known/jwks.json`, and a check that fails restores the previous document and says so in
the audit trail rather than leaving a deployment that only looks rotated. A key an operator withdrew
is the exception: nothing puts it back.

The two rotations differ in exactly one way, and it is worth naming. A JWT key is rotated in **two
phases with a delay between them**, because a client that has cached the JWKS must be able to fetch
the new key before a token names it: `publish` puts the key in the document, and only a later run
`promote`s it to signing. Apple's client secret needs no such phase — Apple validates a self-signed
JWT on its own claims, and a second JWT over the same claims and key is accepted alongside the first
— so it is minted and installed in one step.

`status` is the other half of the schedule question. Nothing here reads a calendar: the policy
turns each secret's own deadline into a "due" and an "alarm", so a job that runs daily rotates what
is due and fails loudly on what is overdue. That is what makes a missed rotation a failing check
rather than a discovery at sign-in time.

Run it as:

    python -m vendors.supabase_auth.rotation.rotate --base /data/identity status
    python -m vendors.supabase_auth.rotation.rotate --base /data/identity apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol

import httpx2
import sentry_sdk

from vendors.supabase_auth.rotation import apple, keys
from vendors.supabase_auth.rotation.keys import SigningKey
from vendors.supabase_auth.rotation.store import Store, redact

logger = logging.getLogger("vendors.supabase_auth.rotation")

MAX_STEPS: Final = 4
"""A settled state machine needs three transitions at most (publish, promote, drop). More than this
means the policy's intervals are degenerate, which is a configuration error and not a long loop."""
PROBE_TIMEOUT: Final = 120.0
PROBE_INTERVAL: Final = 2.0

JWT_KEYS_VARIABLE: Final = "GOTRUE_JWT_KEYS"
APPLE_SECRET_VARIABLE: Final = "GOTRUE_EXTERNAL_APPLE_SECRET"

POLICY_FIELDS: Final = (
    "jwks_url",
    "apple_team_id",
    "apple_key_id",
    "apple_client_id",
    "apple_team_key_file",
    "legacy_hmac_file",
    "key_lifetime_seconds",
    "propagation_seconds",
    "overlap_seconds",
    "apple_lifetime_seconds",
    "apple_renew_before_seconds",
    "apple_alarm_before_seconds",
)


class ConfigError(Exception):
    """The policy or the state on disk cannot be used as it stands."""


@dataclass(frozen=True, slots=True)
class Policy:
    """What a deployment decides, as opposed to what a vendor requires. No secret is in here."""

    jwks_url: str
    apple_team_id: str
    apple_key_id: str
    apple_client_id: str
    apple_team_key_file: str
    legacy_hmac_file: str
    key_lifetime_seconds: int
    propagation_seconds: int
    overlap_seconds: int
    apple_lifetime_seconds: int
    apple_renew_before_seconds: int
    apple_alarm_before_seconds: int

    @property
    def manages_apple(self) -> bool:
        """Whether this deployment offers Apple sign-in. `validate` holds the three identifiers to
        all or none, so one of them answers for the three."""
        return bool(self.apple_client_id)

    @classmethod
    def load(cls, path: Path) -> Policy:
        """Read the policy document, refusing unknown keys: a typo must be loud, not ignored.

        A key beginning with `_` is commentary and is skipped, which is what lets the example in
        `config/rotation.json.example` carry the derivation of each number beside it. The
        distinction is worth the five lines: a policy whose numbers are separated from their
        reasons is a policy nobody can review, and one that accepts anything is a policy where a
        misspelt `key_lifetime_seconds` silently keeps the default.
        """
        loaded: Any = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ConfigError(f"{path} is not a JSON object")
        settings = {name: value for name, value in loaded.items() if not str(name).startswith("_")}
        unknown = sorted(set(settings) - set(POLICY_FIELDS))
        if unknown:
            raise ConfigError(f"{path} has unknown settings: {unknown}")
        missing = sorted(name for name in POLICY_FIELDS if name not in settings)
        if missing:
            raise ConfigError(f"{path} is missing settings: {missing}")
        policy = cls(
            jwks_url=str(settings["jwks_url"]),
            apple_team_id=str(settings["apple_team_id"]),
            apple_key_id=str(settings["apple_key_id"]),
            apple_client_id=str(settings["apple_client_id"]),
            apple_team_key_file=str(settings["apple_team_key_file"]),
            legacy_hmac_file=str(settings["legacy_hmac_file"]),
            key_lifetime_seconds=int(settings["key_lifetime_seconds"]),
            propagation_seconds=int(settings["propagation_seconds"]),
            overlap_seconds=int(settings["overlap_seconds"]),
            apple_lifetime_seconds=int(settings["apple_lifetime_seconds"]),
            apple_renew_before_seconds=int(settings["apple_renew_before_seconds"]),
            apple_alarm_before_seconds=int(settings["apple_alarm_before_seconds"]),
        )
        policy.validate()
        return policy

    def validate(self) -> None:
        if not self.jwks_url:
            raise ConfigError("jwks_url must not be empty")
        identifiers = ("apple_team_id", "apple_key_id", "apple_client_id")
        empty = [name for name in identifiers if not getattr(self, name)]
        if empty and len(empty) < len(identifiers):
            raise ConfigError(f"{empty} must not be empty: all three, or none with Apple off")
        for name in (
            "key_lifetime_seconds",
            "propagation_seconds",
            "overlap_seconds",
            "apple_lifetime_seconds",
            "apple_renew_before_seconds",
            "apple_alarm_before_seconds",
        ):
            if getattr(self, name) <= 0:
                raise ConfigError(f"{name} must be positive")
        if self.apple_lifetime_seconds > apple.MAX_LIFETIME_SECONDS:
            raise ConfigError(
                f"apple_lifetime_seconds may not exceed Apple's {apple.MAX_LIFETIME_SECONDS}"
            )
        if self.apple_renew_before_seconds >= self.apple_lifetime_seconds:
            raise ConfigError("a secret renewed only after it expires is not renewed")
        if self.apple_alarm_before_seconds >= self.apple_renew_before_seconds:
            raise ConfigError("the alarm must leave time to act on the renewal it reports")


class Probe(Protocol):
    """What the rotation asks the running identity provider, so a test can answer it instead.

    It answers with the published key set, not just the key ids, because the rotation has to be able
    to *adopt* keys it did not mint rather than replace them out of existence.
    """

    async def jwks(self) -> list[dict[str, Any]]: ...


@dataclass(frozen=True, slots=True)
class HttpProbe:
    jwks_url: str

    async def jwks(self) -> list[dict[str, Any]]:
        async with httpx2.AsyncClient(timeout=10.0) as client:
            response = await client.get(self.jwks_url)
        response.raise_for_status()
        document: Any = response.json()
        if not isinstance(document, Mapping) or not isinstance(document.get("keys"), list):
            raise ValueError(f"{self.jwks_url} did not answer with a JWKS")
        return [dict(key) for key in document["keys"] if isinstance(key, Mapping)]


def published_kids(jwks: Sequence[Mapping[str, Any]]) -> set[str]:
    """The key ids a published set carries, which is all a verification check needs."""
    return {str(key["kid"]) for key in jwks if key.get("kid")}


@dataclass(frozen=True, slots=True)
class Step:
    action: str
    detail: str


@dataclass(slots=True)
class Outcome:
    steps: list[Step] = field(default_factory=list)
    document_digests: dict[str, str] = field(default_factory=dict)
    verified: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    rolled_back: bool = False
    dry_run: bool = False

    @property
    def ok(self) -> bool:
        return not self.failures


# --------------------------------------------------------------------------------------- planning


def bootstrap_keys(current: list[SigningKey], *, now: int) -> tuple[list[SigningKey], list[Step]]:
    """A deployment with no key at all: make one, because nothing here can proceed without it."""
    if current:
        return current, []
    key = keys.generate(keys.new_kid(), created_at=now)
    return [key], [Step("bootstrapped", f"{key.kid} is the first signing key")]


def plan_keys(
    current: list[SigningKey], *, now: int, policy: Policy, force: bool = False
) -> tuple[list[SigningKey], list[Step]]:
    """Advance the key state machine through every transition that is due, in order.

    Dropping is tried before promoting, so a key whose overlap has elapsed leaves the document at
    the first opportunity rather than whenever some other transition happens to be due.

    `force` is for the operator who needs a new signing key now rather than in ninety days — a
    suspected compromise, or a scheduled rotation that was missed. It only makes the *publish* due
    early; the key still waits out its propagation before it signs, because the window between
    publication and use is what protects a client whose cached JWKS is older than this change.
    """
    planned = list(current)
    steps: list[Step] = []
    for _ in range(MAX_STEPS):
        remaining, dropped = keys.drop_due(planned, now=now)
        if dropped:
            planned = remaining
            steps.append(Step("dropped", f"{', '.join(dropped)} dropped after its overlap"))
            continue
        if keys.promotion_due(planned, now=now):
            previous = keys.active(planned).kid
            planned = keys.promote(planned, now=now, overlap_seconds=policy.overlap_seconds)
            steps.append(
                Step(
                    "promoted",
                    f"{keys.active(planned).kid} signs now; {previous} stays published for "
                    f"{policy.overlap_seconds}s",
                )
            )
            continue
        waiting = any(key.state == keys.PENDING for key in planned)
        due = keys.rotation_due(planned, now=now, key_lifetime_seconds=policy.key_lifetime_seconds)
        if not waiting and (force or due):
            planned = keys.publish(planned, now=now, promote_at=now + policy.propagation_seconds)
            pending = next(key for key in planned if key.state == keys.PENDING)
            steps.append(
                Step(
                    "published",
                    f"{pending.kid} is in the JWKS and signs from {pending.promote_at}, "
                    f"{policy.propagation_seconds}s from now" + (" (forced)" if force else ""),
                )
            )
            continue
        break
    else:
        raise ConfigError("the key state machine did not settle; check the policy's intervals")
    return planned, steps


def plan_apple(secret: apple.ClientSecret | None, *, now: int, policy: Policy) -> bool:
    """Whether Apple's client secret must be minted again on this run.

    There is none, it is near its end, or the deployment's key, team or client is no longer the one
    it was minted from: Apple refuses a secret signed by a key that was revoked, however long the
    secret still had. Never, where the deployment does not offer Apple sign-in.
    """
    if not policy.manages_apple:
        return False
    if secret is None or secret.key_id != policy.apple_key_id:
        return True
    return apple.renew_due(
        secret, now=now, renew_before_seconds=policy.apple_renew_before_seconds
    ) or bool(
        apple.verify(
            secret,
            _read_apple_team_key(policy),
            team_id=policy.apple_team_id,
            client_id=policy.apple_client_id,
            now=now,
        )
    )


# -------------------------------------------------------------------------------------- applying


async def wait_for_kids(probe: Probe, expected: set[str], *, timeout: float) -> set[str]:
    """Poll the live JWKS until it lists the expected keys and no others. What it last listed.

    No others, because a key that was dropped and is still served is still trusted. An answer the
    provider could not give is asked for again: it is swapping its handler while this waits.
    """
    deadline = time.monotonic() + timeout
    seen: set[str] = set()
    while time.monotonic() < deadline:
        try:
            seen = published_kids(await probe.jwks())
        except (httpx2.HTTPError, ValueError) as error:
            logger.warning("the JWKS could not be read: %s", error)
        if seen == expected:
            break
        await asyncio.sleep(PROBE_INTERVAL)
    return seen


async def verify(
    *, probe: Probe, planned: list[SigningKey], timeout: float = PROBE_TIMEOUT
) -> tuple[list[str], list[str]]:
    """Check what the running provider is serving, not what this process wrote."""
    try:
        keys.assert_single_signing_key(planned)
    except ValueError as error:
        return [], [str(error)]
    expected = _kids(planned)
    listed = await wait_for_kids(probe, expected, timeout=timeout)
    if listed != expected:
        return [], [
            f"the JWKS never listed exactly the managed keys {sorted(expected)}; it last listed "
            f"{sorted(listed)}"
        ]
    return [f"the JWKS lists exactly the managed keys: {sorted(expected)}"], []


async def apply(
    deployment: Deployment,
    *,
    probe: Probe,
    now: int | None = None,
    dry_run: bool = False,
    applied_by: str = "scheduler",
    timeout: float = PROBE_TIMEOUT,
    force: bool = False,
    retire: Sequence[str] = (),
    offline: bool = False,
) -> Outcome:
    """Rotate what is due, verify it against the running provider, and roll back if it is not.

    `force` and `retire` are the two things a schedule cannot express and an operator occasionally
    needs: make a rotation due now, and stop trusting one specific key without waiting out its
    overlap. Both are recorded in the audit trail like any other run, because a rotation a person
    asked for is exactly the one whose reason somebody will want later. A withdrawn key stays
    withdrawn: a failed check does not restore the document that held it, and a service that has not
    reloaded yet, and so still publishes it, does not have it adopted again.

    `offline` is for the pass that runs before the service exists: a container's first rotation
    hands GoTrue the key set it will read at startup, so at that moment there is no JWKS to adopt
    from, no served document to compare against, and nothing to roll back to. Every later pass is a
    live one, and this one says so in its outcome rather than reporting an empty verification.
    """
    moment = int(time.time()) if now is None else now
    state = deployment.store.load_state()
    # Asked twice for the same key, the second answer is this pass's check of the service.
    retire = [kid for kid in retire if kid not in _withdrawn(state)]
    current, bootstrap = bootstrap_keys(_load_keys(state), now=moment)
    # Before anything is written: whatever the provider is already publishing stays published, even
    # if this tool never minted it. Otherwise the first write would revoke live tokens.
    current, adopted = keys.adopt(
        current,
        [] if offline else _adoptable(await probe.jwks(), state),
        now=moment,
        overlap_seconds=deployment.policy.overlap_seconds,
    )
    requested: list[Step] = []
    if retire:
        try:
            current, retired_kids = keys.retire_now(current, kids=retire, now=moment)
        except ValueError as error:
            raise ConfigError(str(error)) from error
        requested = [
            Step("retiring", f"{kid} stops being published on this run") for kid in retired_kids
        ]
    secret = _load_apple(state)
    planned, steps = plan_keys(current, now=moment, policy=deployment.policy, force=force)
    steps = [*bootstrap, *requested, *steps]
    if adopted:
        steps.insert(
            0,
            Step(
                "adopted",
                f"{', '.join(adopted)} was already published and is kept until its overlap ends, "
                f"because tokens signed under it are still in circulation",
            ),
        )
    forget: tuple[str, ...] = ()
    if secret is not None and not deployment.policy.manages_apple:
        steps.append(
            Step("apple-dropped", f"the client secret for {secret.key_id}: Apple sign-in is off")
        )
        # Forgotten in the state a rollback restores as well as in the one this pass writes.
        secret = None
        state = {**state, "apple": None}
        forget = (APPLE_SECRET_VARIABLE,)
    if plan_apple(secret, now=moment, policy=deployment.policy):
        team_key = _read_apple_team_key(deployment.policy)
        secret = apple.mint(
            team_key,
            team_id=deployment.policy.apple_team_id,
            key_id=deployment.policy.apple_key_id,
            client_id=deployment.policy.apple_client_id,
            lifetime_seconds=deployment.policy.apple_lifetime_seconds,
            issued_at=moment,
        )
        # Checked before it is written, because Apple cannot be asked and a bad secret would stop
        # sign-ins the moment the provider reloaded it. A refusal here writes nothing at all.
        problems = apple.verify(
            secret,
            team_key,
            team_id=deployment.policy.apple_team_id,
            client_id=deployment.policy.apple_client_id,
            now=moment,
        )
        if problems:
            return Outcome(steps=steps, failures=problems, dry_run=dry_run)
        steps.append(
            Step(
                "apple-renewed",
                f"a client secret for {secret.key_id} good until {secret.expires_at}",
            )
        )
    outcome = Outcome(steps=steps, dry_run=dry_run)
    if not steps:
        logger.info("nothing is due")
        if not offline:
            # Nothing was written, so nothing is put back. What this can find is a provider that is
            # not reading the document at all, which no later rotation would ever reach.
            outcome.verified, outcome.failures = await verify(
                probe=probe, planned=planned, timeout=timeout
            )
        return outcome

    document = _document(planned, secret, _read_legacy_hmac(deployment.policy))
    outcome.document_digests = redact(document)
    if dry_run:
        logger.info("would write %s", sorted(document))
        return outcome

    before = deployment.store.read_config()
    deployment.store.write_config(document, forget=forget)
    deployment.store.save_state(
        _state(planned, secret, moment, withdrawn={*_withdrawn(state), *retire})
    )
    verified: list[str]
    failures: list[str]
    if offline:
        # Nothing is running to ask yet. The first live pass is what confirms this document, and the
        # audit trail records which of the two this was.
        verified = ["not checked: this pass ran before the service was up"]
        failures = []
    else:
        verified, failures = await verify(probe=probe, planned=planned, timeout=timeout)
    outcome.verified = verified
    outcome.failures = failures
    if failures:
        logger.error("verification failed: %s", failures)
        # A first document has nothing before it, and what came before a withdrawal trusts the key
        # that was withdrawn. Either stays, and so does the state that describes it.
        outcome.rolled_back = not retire and deployment.store.rollback()
        if outcome.rolled_back:
            deployment.store.save_state(state)
            before_kids = _kids(current)
            if await wait_for_kids(probe, before_kids, timeout=timeout) != before_kids:
                outcome.failures.append("the previous document could not be confirmed live")
    deployment.store.append_audit(
        {
            "at": moment,
            "applied_by": applied_by,
            "steps": [{"action": step.action, "detail": step.detail} for step in steps],
            "keys": keys.summary(planned, now=moment),
            "apple": _apple_audit(secret),
            "verified": verified,
            "failures": failures,
            "rolled_back": outcome.rolled_back,
            "document": outcome.document_digests,
            "previous_document": redact(before),
        }
    )
    return outcome


# ---------------------------------------------------------------------------------------- status


@dataclass(frozen=True, slots=True)
class Status:
    keys: list[dict[str, Any]]
    apple: dict[str, Any] | None
    due: list[str]
    alarms: list[str]


def status(
    deployment: Deployment,
    *,
    now: int | None = None,
    published: Sequence[Mapping[str, Any]] = (),
) -> Status:
    """What is due and what is overdue, from the material's own deadlines.

    `published` is the live key set when the caller has it, so the report counts the keys the
    provider is publishing that this tool did not mint rather than appearing to have lost them.
    """
    moment = int(time.time()) if now is None else now
    state = deployment.store.load_state()
    current, bootstrap = bootstrap_keys(_load_keys(state), now=moment)
    current, adopted = keys.adopt(
        current,
        _adoptable(published, state),
        now=moment,
        overlap_seconds=deployment.policy.overlap_seconds,
    )
    secret = _load_apple(state)
    due: list[str] = [step.action for step in bootstrap]
    if adopted:
        due.append("adopted")
    alarms: list[str] = []
    _, steps = plan_keys(current, now=moment, policy=deployment.policy)
    due.extend(step.action for step in steps)
    if plan_apple(secret, now=moment, policy=deployment.policy):
        due.append("apple-renewed")
    if secret is not None and not deployment.policy.manages_apple:
        due.append("apple-dropped")
    active = keys.active(current)
    age = moment - active.created_at
    if age > deployment.policy.key_lifetime_seconds + deployment.policy.propagation_seconds:
        alarms.append(
            f"the signing key {active.kid} is {age}s old and its lifetime is "
            f"{deployment.policy.key_lifetime_seconds}s: a rotation was due and did not happen"
        )
    if (
        secret is not None
        and deployment.policy.manages_apple
        and apple.alarm(
            secret, now=moment, alarm_before_seconds=deployment.policy.apple_alarm_before_seconds
        )
    ):
        alarms.append(
            f"the Apple client secret expires in {secret.expires_at - moment}s and was not renewed"
        )
    apple_status = _apple_audit(secret)
    return Status(
        keys=keys.summary(current, now=moment), apple=apple_status, due=due, alarms=alarms
    )


# --------------------------------------------------------------------------------------- plumbing


@dataclass(frozen=True, slots=True)
class Deployment:
    store: Store
    policy: Policy


def _load_keys(state: Mapping[str, Any]) -> list[SigningKey]:
    raw = state.get("keys")
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ConfigError("the state's keys are not a list")
    return [keys.from_state(entry) for entry in raw]


def _load_apple(state: Mapping[str, Any]) -> apple.ClientSecret | None:
    raw = state.get("apple")
    if not raw:
        return None
    if not isinstance(raw, Mapping):
        raise ConfigError("the state's apple entry is not an object")
    return apple.ClientSecret(
        token=str(raw["token"]),
        key_id=str(raw["key_id"]),
        fingerprint=str(raw["fingerprint"]),
        issued_at=int(raw["issued_at"]),
        expires_at=int(raw["expires_at"]),
    )


def _state(
    planned: list[SigningKey],
    secret: apple.ClientSecret | None,
    moment: int,
    *,
    withdrawn: Iterable[str],
) -> dict[str, Any]:
    return {
        "updated_at": moment,
        "keys": [keys.as_state(key) for key in planned],
        "apple": _apple_state(secret),
        "withdrawn": sorted(withdrawn),
    }


def _withdrawn(state: Mapping[str, Any]) -> list[str]:
    """The keys an operator has withdrawn, which no pass may publish again."""
    return [str(kid) for kid in state.get("withdrawn", ())]


def _adoptable(
    published: Sequence[Mapping[str, Any]], state: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """What the service publishes, less the withdrawn keys it has not let go of yet."""
    withdrawn = _withdrawn(state)
    return [jwk for jwk in published if jwk.get("kid") not in withdrawn]


def _apple_state(secret: apple.ClientSecret | None) -> dict[str, Any] | None:
    if secret is None:
        return None
    return {
        "token": secret.token,
        "key_id": secret.key_id,
        "fingerprint": secret.fingerprint,
        "issued_at": secret.issued_at,
        "expires_at": secret.expires_at,
    }


def _apple_audit(secret: apple.ClientSecret | None) -> dict[str, Any] | None:
    """The same identity as the state, without the token: a trail that cannot sign anything."""
    if secret is None:
        return None
    return {
        "key_id": secret.key_id,
        "fingerprint": secret.fingerprint,
        "issued_at": secret.issued_at,
        "expires_at": secret.expires_at,
    }


def _document(
    planned: list[SigningKey],
    secret: apple.ClientSecret | None,
    legacy_hmac: bytes | None,
) -> dict[str, str]:
    document = {JWT_KEYS_VARIABLE: keys.keyset_json(planned, legacy_hmac=legacy_hmac)}
    if secret is not None:
        document[APPLE_SECRET_VARIABLE] = secret.token
    return document


def _read_legacy_hmac(policy: Policy) -> bytes | None:
    """`GOTRUE_JWT_SECRET`'s bytes, from the file the entrypoint wrote them to; none if unset.

    The setting is optional because a deployment that never calls the admin API has no use for the
    entry. An empty path means that; a path that does not exist, or a file that is empty, is a
    configuration that meant to carry the entry and cannot, which is an error and not a shrug.
    """
    if not policy.legacy_hmac_file:
        return None
    path = Path(policy.legacy_hmac_file)
    if not path.exists():
        raise ConfigError(f"the legacy HMAC secret is not at {path}")
    secret = path.read_bytes()
    if not secret:
        raise ConfigError(f"the legacy HMAC secret at {path} is empty")
    return secret


def _read_apple_team_key(policy: Policy) -> bytes:
    path = Path(policy.apple_team_key_file)
    if not path.exists():
        raise ConfigError(f"the Apple team key is not at {path}")
    return path.read_bytes()


def _kids(current: list[SigningKey]) -> set[str]:
    return {key.kid for key in current}


# ------------------------------------------------------------------------------------------- main


def _has_alarm(status: Status) -> bool:
    return bool(status.alarms)


def _seconds(value: Any) -> str:
    return "-" if value is None else f"{value}s"


def _render(status: Status, outcome: Outcome | None = None) -> str:
    lines = ["# Identity rotation", "", "## Keys", ""]
    for key in status.keys:
        lines.append(
            f"- {key['kid']} {key['state']}, age {key['age_seconds']}s, "
            f"promote in {_seconds(key['promote_in_seconds'])}, "
            f"retires in {_seconds(key['retires_in_seconds'])}"
        )
    lines += ["", "## Apple client secret", ""]
    if status.apple is None:
        lines.append("- none is installed")
    else:
        lines.append(
            f"- key {status.apple['key_id']} (fingerprint {status.apple['fingerprint']}) "
            f"expires at {status.apple['expires_at']}"
        )
    lines += ["", "## Due", ""] + [f"- {item}" for item in status.due or ["nothing"]]
    lines += ["", "## Alarms", ""] + [f"- {item}" for item in status.alarms or ["none"]]
    if outcome is not None:
        lines += ["", "## This run", ""]
        lines += [f"- {step.action}: {step.detail}" for step in outcome.steps]
        lines += [f"- verified: {item}" for item in outcome.verified]
        lines += [f"- failure: {item}" for item in outcome.failures]
        if outcome.rolled_back:
            lines.append("- rolled back to the previous document")
    lines.append("")
    return "\n".join(lines)


def _policy_path(base: Path, given: Path | None) -> Path:
    candidate = given if given is not None else base / "rotation.json"
    if not candidate.exists():
        raise ConfigError(f"no policy at {candidate}")
    return candidate


def compose_policy(
    *,
    template: Path,
    out: Path,
    overrides: Mapping[str, str],
) -> Policy:
    """Write the effective policy: the shipped intervals, with this deployment's identifiers.

    The two halves are kept apart on purpose. The *intervals* are a property of the design — a
    90-day key lifetime, an overlap derived from the access-token lifetime — and they ship with the
    package so that they cannot drift per deployment. The *identifiers* are a property of the
    deployment: an Apple team id, a key id, a Services ID, a path, and the local JWKS URL. A policy
    file carrying both would make every deployment's copy of the lifetime a value somebody has to
    keep in step with the documentation, which is how a rotation interval silently becomes 30 days
    in one environment and 90 in another.

    Written `0600` because the composed document is not a secret but sits beside the state
    directory, and a readable-by-anyone file in that tree invites the next one to be.
    """
    document: Any = json.loads(template.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ConfigError(f"{template} is not a JSON object")
    composed = {**document, **{name: value for name, value in overrides.items() if value}}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(composed, indent=2) + "\n", encoding="utf-8")
    out.chmod(0o600)
    return Policy.load(out)


def _configure_alarms(dsn: str | None) -> bool:
    """Send alarms where the rest of the deployment sends them (§32.17).

    Everywhere else in this repository an alert *is* an error-level log
    (`eulen/analytics/metrics.py`), and Sentry is what turns those into something a person sees.
    This process runs in the identity service's own container, with no logger wired to the backend's
    handler, so it is given the same project's DSN and reports directly.

    Absent means the alarm is this container's own error log, which the platform retains and shows
    — quieter, and never silent: the alarm is written at `error` either way, and the command's exit
    status is non-zero, which is what makes an overdue rotation a failing check rather than a
    discovery at sign-in time.

    An alarm names a key id, a fingerprint and an expiry instant. A crash is reported too, by the
    SDK's own excepthook, and the frames it passed through hold the private half of the signing key,
    the admin secret and Apple's team key: `include_local_variables` is off because the SDK would
    otherwise send them. What it still sends is the message, the source lines, this command line and
    the log lines before it, and none of those may carry material.
    """
    if not dsn:
        return False
    sentry_sdk.init(
        dsn=dsn,
        traces_sample_rate=0.0,
        send_default_pii=False,
        include_local_variables=False,
    )
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True, help="the deployment's identity root")
    parser.add_argument(
        "--policy", type=Path, default=None, help="defaults to <base>/rotation.json"
    )
    parser.add_argument(
        "--sentry-dsn",
        default=None,
        help="where an alarm goes; absent leaves it in this container's error log",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    key_parser = sub.add_parser(
        "check-apple-key", help="exit 1 unless the file is a key Apple could have issued"
    )
    key_parser.add_argument("file", type=Path)
    apply_parser = sub.add_parser("apply")
    apply_parser.add_argument("--dry-run", action="store_true")
    # Who asked for this, for the audit trail. A flag rather than an environment variable, because
    # this package reads nothing ambient: its whole configuration is `--policy` and this command
    # line, which is what lets a rotation be reproduced exactly from its audit record. The daily
    # loop passes `--applied-by daily-loop`; a person passes their own name.
    apply_parser.add_argument("--applied-by", default="scheduler")
    apply_parser.add_argument("--timeout", type=float, default=PROBE_TIMEOUT)
    apply_parser.add_argument(
        "--force",
        action="store_true",
        help="publish a new signing key now instead of when the lifetime says so",
    )
    apply_parser.add_argument(
        "--retire",
        action="append",
        default=[],
        metavar="KID",
        help="stop publishing this key on this run, without waiting out its overlap (repeatable)",
    )
    apply_parser.add_argument(
        "--offline",
        action="store_true",
        help="the service is not up yet: write the document, and let the next pass confirm it",
    )
    policy_parser = sub.add_parser("policy", help="compose the effective policy from a template")
    policy_parser.add_argument("--template", type=Path, required=True)
    policy_parser.add_argument("--out", type=Path, required=True)
    # The three identifiers and the key together, or none of them: without them Apple is off.
    policy_parser.add_argument("--apple-team-id", default="")
    policy_parser.add_argument("--apple-key-id", default="")
    policy_parser.add_argument("--apple-client-id", default="")
    policy_parser.add_argument("--apple-team-key-file", default="")
    policy_parser.add_argument(
        "--legacy-hmac-file",
        default="",
        help="file holding GOTRUE_JWT_SECRET; adds the entry the admin API needs",
    )
    policy_parser.add_argument("--jwks-url", required=True)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    alarms_wired = _configure_alarms(args.sentry_dsn)

    if args.command == "check-apple-key":
        raise SystemExit(0 if apple.usable(args.file.read_bytes()) else 1)
    if args.command == "policy":
        composed = compose_policy(
            template=args.template,
            out=args.out,
            overrides={
                "apple_team_id": args.apple_team_id,
                "apple_key_id": args.apple_key_id,
                "apple_client_id": args.apple_client_id,
                "apple_team_key_file": args.apple_team_key_file,
                "legacy_hmac_file": args.legacy_hmac_file,
                "jwks_url": args.jwks_url,
            },
        )
        logger.info(
            "policy composed at %s, %s",
            args.out,
            f"for Apple team {composed.apple_team_id}"
            if composed.manages_apple
            else "with Apple sign-in off",
        )
        return

    base: Path = args.base.resolve()
    policy = Policy.load(_policy_path(base, args.policy))
    deployment = Deployment(store=Store(base=base), policy=policy)
    if args.command == "status":
        current = asyncio.run(_status_with_live_keys(deployment))
        sys.stdout.write(_render(current))
        for alarm in current.alarms:
            logger.error("identity rotation alarm: %s", alarm)
            if alarms_wired:
                sentry_sdk.capture_message(f"identity rotation alarm: {alarm}", level="error")
        raise SystemExit(2 if _has_alarm(current) else 0)
    with deployment.store.alone():
        outcome = asyncio.run(
            apply(
                deployment,
                probe=HttpProbe(policy.jwks_url),
                dry_run=args.dry_run,
                applied_by=args.applied_by,
                timeout=args.timeout,
                force=args.force,
                retire=args.retire,
                offline=args.offline,
            )
        )
    sys.stdout.write(_render(asyncio.run(_status_with_live_keys(deployment)), outcome))
    if not outcome.ok:
        for failure in outcome.failures:
            if alarms_wired:
                sentry_sdk.capture_message(f"identity rotation failed: {failure}", level="error")
    raise SystemExit(0 if outcome.ok else 1)


async def _status_with_live_keys(deployment: Deployment) -> Status:
    """What the provider is publishing now, so `status` counts keys this tool did not mint."""
    probe = HttpProbe(deployment.policy.jwks_url)
    try:
        published = await probe.jwks()
    except Exception as error:  # a status report is still useful when the provider is unreachable
        logger.warning("the key set could not be read, reporting without it: %s", error)
        published = []
    return status(deployment, published=published)


if __name__ == "__main__":
    main()
