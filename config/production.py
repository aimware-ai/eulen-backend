"""Production profile — refuses to boot without the secrets that must never fall back.

§30.3 names the variables production requires and local/test do not: `DATABASE_URL`,
`REDIS_URL`, the provider key, both payment processor secrets, and the Track A shared
secret. Each is narrowed here from `str | None` to `str`, which makes a missing one a
validation error at construction -- the process exits before serving a request rather than
starting up and discovering the gap under load.

**The payment processor's two are required by a validator rather than by narrowing**
(`_the_processor_in_use_carries_its_secrets`), because which two depends on
`BILLING_PROVIDER`: a deployment on Dodo Payments must not be made to invent a Stripe key,
and one on Stripe must not start without its own.

Why these and not every variable: each one, if silently absent, produces a backend that
appears to work while doing something other than what it believes it is doing -- running
against no database, metering against no Redis, calling no provider, taking no payment,
or reporting to Track A over an unsigned channel. The rest of the surface degrades
honestly instead: an absent Springer key is a skipped rung of §10.1.1's source hierarchy,
not a broken deployment.

**The OCR service is the seventh and eighth, added after §30.3 was written and by the same
test it states.** §30.3's list predates §10.3.4's acceptance gate: when it was written the
OCR engine was `[OPEN]`, every candidate was a local library, and there was no OCR
credential for it to name. The gate has since selected a hosted service as the exclusive
production OCR path, and an absent endpoint or key does *not* degrade honestly. Images and
handwriting do leave the accepted-type registry (§32.44) -- but **a scanned PDF does not**:
`application/pdf` stays published because the born-digital branch still serves it, so the
upload is accepted, stored, queued, and only then refused with
`RouteUnavailableError(PAGED)`. That is a student waiting for a rejection §7.6 says should
not exist, and it is the "appears to work while doing something else" failure this list
exists to prevent -- not a skipped rung.

Reversing it is two lines here and two below. A deployment that genuinely wants no OCR --
a text-only pilot, say -- is a Founder decision rather than a configuration accident, and
this is the mechanism that makes it one.

Pydantic reports *all* missing required fields in one error, so a misconfigured deploy
names everything that is wrong on the first attempt rather than one variable per
restart.

Everything else about production is inherited. In particular, §25.5's rule that a
not-configured dependency is a boot failure in production is exactly what the narrowing
below implements; there is no separate runtime check that could disagree with it.
"""

from __future__ import annotations

from typing import ClassVar, Final, Self

from pydantic import model_validator

from config.base import AppSettings, Environment

PROCESSOR_SECRETS: Final[dict[str, tuple[str, ...]]] = {
    "stripe": ("stripe_secret_key", "stripe_webhook_secret"),
    "dodo": (
        "dodo_payments_api_key",
        "dodo_payments_webhook_key",
        "dodo_payments_metadata_secrets",
    ),
}
"""What production requires of the payment processor in use, by `billing_provider`: its API
key, its webhook signing secret and, for Dodo Payments, the secret its checkouts are signed
with. The other processor's are not asked for: nothing reads them."""


class ProductionSettings(AppSettings):
    """Settings for a deployed environment."""

    environment: ClassVar[Environment] = Environment.PRODUCTION

    database_url: str
    redis_url: str
    inference_api_key: str
    track_a_shared_secret: str
    ingestion_ocr_endpoint: str
    ingestion_ocr_api_key: str

    @model_validator(mode="after")
    def _vendor_tokens_are_never_stored_in_the_clear(self) -> Self:
        """A deployment that offers Zotero or Mendeley must hold the key their tokens are
        encrypted with.

        Not narrowed to required like the fields above, because a deployment with neither vendor
        needs no key and must not be forced to invent one; but the combination "a vendor
        application configured, no key" would accept a student's grant and have nowhere safe to
        put it, so it is refused at boot rather than discovered at the first connection.
        """
        offers_a_vendor = any(
            value is not None
            for value in (
                self.zotero_client_id,
                self.zotero_client_secret,
                self.mendeley_client_id,
                self.mendeley_client_secret,
            )
        )
        if offers_a_vendor and self.oauth_token_encryption_keys is None:
            raise ValueError(
                "OAUTH_TOKEN_ENCRYPTION_KEYS is required when a Zotero or Mendeley application "
                "is configured: a student's token is never stored unencrypted"
            )
        return self

    @model_validator(mode="after")
    def _the_processor_in_use_carries_its_secrets(self) -> Self:
        """A production deployment holds the secrets of the payment processor it uses
        (`PROCESSOR_SECRETS`, §30.3).

        Without the API key it takes no payment while appearing to; without the webhook
        signing secret every webhook is refused, so a payment taken never reaches the plan it
        paid for; and without the secret Dodo Payments' checkouts are signed with, none is
        opened.
        """
        missing = [
            name.upper()
            for name in PROCESSOR_SECRETS[self.billing_provider]
            if getattr(self, name) is None
        ]
        if missing:
            raise ValueError(
                f"{', '.join(missing)} is required while BILLING_PROVIDER is "
                f"{self.billing_provider}"
            )
        return self

    @model_validator(mode="after")
    def _stripe_is_reached_at_its_own_address(self) -> Self:
        """A production deployment talks to Stripe itself, never to a stand-in.

        `STRIPE_API_BASE` exists for the test stack's stand-in at the payment boundary. Set in
        production, it would send the secret key and every checkout to whatever answers at that
        address, so it is refused at boot rather than honoured.
        """
        if self.stripe_api_base is not None:
            raise ValueError("STRIPE_API_BASE must not be set in production")
        return self

    @model_validator(mode="after")
    def _a_gateway_carries_its_credential(self) -> Self:
        """A production deployment that names the model gateway must hold its key.

        Not narrowed to required, because a deployment may run without any gateway-served
        model; but a gateway with no key would boot and then fail every embedding,
        transcription and rerank call, so the combination is refused at boot.
        """
        if self.model_gateway_base_url is not None and self.model_gateway_api_key is None:
            raise ValueError("MODEL_GATEWAY_API_KEY is required when MODEL_GATEWAY_BASE_URL is set")
        return self

    @model_validator(mode="after")
    def _account_email_travels_over_tls(self) -> Self:
        """A production account email's link, and the request that sends it, use `https`.

        The link carries a one-time value that signs a student in or resets their password, so
        a `http` client origin would put it on the wire in the clear the moment it is
        followed; the request to the mail provider carries the same link and the provider's
        key. Plain `http` exists for CI's end-to-end run against local servers (§32.115) and
        for no deployment.
        """
        if self.client_origin is not None and not self.client_origin.startswith("https://"):
            raise ValueError("CLIENT_ORIGIN must use https in production")
        if not self.email_api_url.startswith("https://"):
            raise ValueError("EMAIL_API_URL must use https in production")
        return self

    @model_validator(mode="after")
    def _notification_email_can_be_unsubscribed_from(self) -> Self:
        """A production process that can send email can sign the unsubscribe link every
        notification email carries (§32.117, RFC 8058).

        Not narrowed to required, because a process with no mail provider sends nothing and
        needs neither; but a process that sends notification email without them would send
        mail with no one-click unsubscribe — which the large mailbox providers treat as a
        sender defect — or an `api` that could not honour the links already sent. So the
        combination is refused at boot.
        """
        if self.email_api_key is None:
            return self
        missing = [
            name
            for name, value in (
                ("NOTIFICATION_UNSUBSCRIBE_SECRETS", self.notification_unsubscribe_secrets),
                ("API_ORIGIN", self.api_origin),
            )
            if value is None
        ]
        if missing:
            raise ValueError(f"{', '.join(missing)} is required beside EMAIL_API_KEY (§32.117)")
        if self.api_origin is not None and not self.api_origin.startswith("https://"):
            raise ValueError("API_ORIGIN must use https in production")
        return self

    @model_validator(mode="after")
    def _a_gateway_serves_the_retrieval_stages(self) -> Self:
        """A production deployment on the model gateway must name the reranker and page embedder.

        Each degrades silently when absent: retrieval would rank as it did before they were
        measured (§32.109), and nothing would say so. Refused at boot, for a deployment that has a
        gateway to serve them.
        """
        if self.model_gateway_base_url is None:
            return self
        missing = [
            name
            for name, value in (
                ("RETRIEVAL_RERANKER_MODEL", self.retrieval_reranker_model),
                ("VISUAL_EMBEDDING_MODEL", self.visual_embedding_model),
            )
            if value is None
        ]
        if missing:
            raise ValueError(f"{', '.join(missing)} is required beside a model gateway (§32.109)")
        return self


REQUIRED_IN_PRODUCTION: tuple[str, ...] = (
    "database_url",
    "redis_url",
    "inference_api_key",
    "track_a_shared_secret",
    "ingestion_ocr_endpoint",
    "ingestion_ocr_api_key",
)
"""The fields `ProductionSettings` narrows to required. The payment processor's secrets are
required too, by `_the_processor_in_use_carries_its_secrets`: which ones depends on a value.

Declared as data as well as as annotations so the property can be asserted directly:
`tests/config/test_settings.py` checks that this tuple and the set of fields actually
narrowed on `ProductionSettings` are the same, which stops the list and the class
drifting apart.
"""
