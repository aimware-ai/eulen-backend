"""Redaction, applied at the logging boundary rather than at call sites (§25.1).

The distinction matters and is the whole design. If redaction lived at call sites, it
would hold only for the call sites that remembered it -- and a log line emitted by a
third-party library, or by a future module written by someone who did not read §25.1,
would carry a credential verbatim. Eulen retains conversations **indefinitely** (§4.6),
so a leaked key in an error string is a permanent record, not a transient one (§21.1).
Putting the redactor in the formatter makes it unconditional: nothing reaches a handler
without passing through it.

Three things are redacted:

1. **Values of credential-shaped structured fields** -- anything one of whose name
   segments starts with a credential marker (`key`, `secret`, `token`, `password`,
   `auth`, ...). Deliberately over-inclusive within that rule: over-redacting `cache_key`
   costs a debugging detail, under-redacting `api_key` costs a permanent credential
   leak. The one carve-out is `NON_CREDENTIAL_SEGMENTS`, which keeps the provider's
   token *counts* loggable -- they are the measurement §25.2's whole cost ledger is
   built from.
2. **Values of content-shaped structured fields** -- `content`, `reasoning_content`,
   `messages`, `prompt`, `quote` and their kin, matched by exact name rather than by
   substring so ordinary diagnostics are unaffected. §25.1 forbids logging message
   content verbatim. A call site that needs a size logs an explicit non-sensitive field
   such as `content_chars`; it never logs the text.
3. **Credential-shaped text anywhere in a message or an exception string** -- bearer
   tokens, JWTs, Eulen Kit keys, Stripe keys, and credentials embedded in connection-string
   userinfo. Plus every live configured secret value (§21.1's "any error names the failing entry
   point and never the key"), so a provider that echoes a key back inside an error
   cannot write it to the log. And two things nobody chose to log: the row a Postgres error
   quotes when it refuses one, and what an address carries in its query, which is the words a
   student searched for as often as it is a key.

The same redactor is what Sentry's `before_send` hook applies (`sentry.py`), so an
exception reaches Sentry scrubbed exactly as it reaches the log.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from enum import Enum
from typing import Any, Final

REDACTED: Final = "[redacted]"

_MAX_DEPTH: Final = 6
"""Recursion bound for nested structured fields. A structure deeper than this is
replaced wholesale rather than walked -- an unbounded walk over a cyclic or
pathological object is a denial of service in the logging path."""

_MIN_SECRET_LENGTH: Final = 8
"""Configured values shorter than this are not substring-scrubbed from free text. A
two-character secret would match everywhere and redact the log into uselessness; a
value that short is a configuration defect, not something to paper over here."""

CREDENTIAL_FIELD_MARKERS: Final[frozenset[str]] = frozenset(
    {
        "auth",
        "cookie",
        "credential",
        "dsn",
        "jwt",
        "key",
        "passwd",
        "password",
        "secret",
        "session",
        "signature",
        "token",
    }
)
"""Markers that mark a structured field as carrying a credential.

Matched against the field name's **segments** -- `access_token` splits to
`("access", "token")` -- and a segment matches if it starts with a marker, so
`authorization` matches `auth` and `cookies` matches `cookie`. Segment matching rather
than plain substring matching is what stops `monkey_patched` matching `key`.
"""

NON_CREDENTIAL_SEGMENTS: Final[frozenset[str]] = frozenset(
    {"author", "authors", "keyword", "keywords", "tokenized", "tokenizer", "tokens"}
)
"""Segments that prefix-match a marker but never denote a credential.

`tokens` is the load-bearing one. §9.3 puts `usage_input_tokens`,
`usage_cached_input_tokens` and `usage_output_tokens` on every generation, and §25.2's
cost ledger and §25.3's cached-vs-uncached ratio are built from exactly those numbers.
Redacting them would blind the one measurement that turns the credit model's assumptions
into facts. The distinction is real rather than convenient: in this codebase's
vocabulary a credential is always the singular `token` and a count is always the plural
`tokens`.

`author` and `authors` are the same kind of entry, and they are matched **exactly** rather
than by prefix, which is the whole point of the distinction: `authority` does not appear
here, and neither does the `authorization` header — both still match `auth` and are still
redacted. What the two entries stop is the accident that made §25.4's archive unusable in
the one place it matters most: `messages.author_user_id` was `[redacted]` on every row of
every message, so an investigation into what happened in a shared thread could not say who
wrote what, and `reference_import_records.authors` — a bibliography's authors — was blank.
Neither is a credential in any sense; a person's name is not a secret the way a token is.
"""

_SEGMENT_SPLIT: Final = re.compile(r"[^a-z0-9]+")

NON_CREDENTIAL_FIELDS: Final[frozenset[str]] = frozenset(
    {"council_session_id", "kit_key_id", "session_id", "token_count"}
)
"""Whole field names that prefix-match a marker but do not denote a credential.

Matched against the **entire name**, not a segment: `session` and `token` stay in
`CREDENTIAL_FIELD_MARKERS`, so `stripe_checkout_session_id` and `access_token` are still
redacted, and only these names are exempt.

Each is a §25.4 archive column whose redaction made the archive say less than it must.
`council_takes.session_id`, and `kit_requests.council_session_id`, is the council session an answer
belongs to — a UUID naming the account's own artifact, and the join an investigation into a council
run needs. `kit_key_id` is the row of the Eulen Kit key a conversation, a request or a file came
with, and not the key: what would use one is `kit_keys.secret_hash`, which stays redacted.
`corpus_chunks.token_count` is a length, the counterpart of `content_chars`, and the same
singular/plural distinction `NON_CREDENTIAL_SEGMENTS` draws for `usage_input_tokens`.
"""

CONTENT_FIELD_NAMES: Final[frozenset[str]] = frozenset(
    {
        "abstract",
        "body",
        "chunk",
        "content",
        "email",
        "http.query",
        "message",
        "messages",
        "prompt",
        "query",
        "query_string",
        "quote",
        "reasoning_content",
        "system_prompt",
        "text",
    }
)
"""Exact field names that carry user or model-visible content (§25.1). `http.query` and
`query_string` are where Sentry's SDK puts the query of a request sent and of one received."""

_TEXT_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Authorization headers and any other bearer-token presentation.
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + REDACTED),
    # JSON Web Tokens, in a header or loose in a message.
    (re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"), REDACTED),
    # Stripe secret, restricted and webhook-signing keys (§19.1), and the Standard Webhooks
    # secret the identity provider and Dodo Payments each sign their deliveries with, whose
    # `whsec_` body is standard base64 and so carries `+`, `/` and `=` (§32.115). Stopping at
    # the first `+` would have left the rest of that secret in the line.
    (re.compile(r"\b(?:sk|rk|whsec)_[A-Za-z0-9_+/=]{8,}"), REDACTED),
    # An Eulen Kit key (`accounts.kit_keys`), whole or cut short.
    (re.compile(r"\beulen_kit_[A-Za-z0-9_-]{8,}"), REDACTED),
    # The values in an address's query, whoever wrote the line: the access log, an HTTP library that
    # logs each request it sends, an error quoting the address it failed at. They are a search, a
    # signature, a one-time code. The names stay, because "the API key was refused" and "the
    # signature was refused" are different diagnoses.
    (re.compile(r"([?&][^\s?&=]+=)[^\s&]+"), r"\1" + REDACTED),
    # The two vendors that take theirs in the path: the Zotero key a revocation names, and the
    # words of a DOAJ search.
    (
        re.compile(r"(//(?:api\.zotero\.org/keys|doaj\.org/api/search/articles)/)[^\s/?]+"),
        r"\1" + REDACTED,
    ),
    # Credentials embedded in connection-string userinfo, e.g. postgres://u:p@host, or
    # redis://:p@host, which names no user.
    (re.compile(r"(?<=://)[^/\s:@]*:[^/\s@]+(?=@)"), REDACTED),
    # The refused row or key a Postgres error quotes in its DETAIL, up to whatever follows it: the
    # statement, a hint, or the next traceback. The constraint's name comes before it and stays.
    (
        re.compile(
            r"(?s)(\bDETAIL:  ).*?"
            r"(?=\n\[SQL: |\nHINT:  |\n\n(?:The above exception|During handling)|\s*\Z)"
        ),
        r"\1" + REDACTED,
    ),
)


def field_name(name: object) -> str:
    """The text a structured field's name is classified, and serialized, under.

    **A mapping's keys are not guaranteed to be strings.** An enum member, an integer id or
    a `uuid.UUID` is an ordinary key in an error payload or a diagnostic mapping, and
    calling `.lower()` on one raised inside the log formatter — a redaction boundary that
    crashes on the record it was handed is worse than one that redacts too much, because
    the record is lost *and* the exception replaces whatever was being reported. Normalizing
    here rather than at each call site is also what makes the log formatter and Sentry's
    event walker classify the same key the same way.

    An enum is read by its **value**, so `Purpose.CHAT` matches the text `chat` its wire
    form uses. Every other non-string key is rendered with `str`, which is what the JSON
    serializer would have written for it.
    """
    if isinstance(name, str):
        return name
    if isinstance(name, Enum):
        value = name.value
        return value if isinstance(value, str) else str(value)
    return str(name)


def is_credential_field(name: object) -> bool:
    """Whether a structured field's name says its value is a credential."""
    lowered = field_name(name).lower()
    if lowered in NON_CREDENTIAL_FIELDS:
        return False
    segments = [segment for segment in _SEGMENT_SPLIT.split(lowered) if segment]
    return any(
        segment not in NON_CREDENTIAL_SEGMENTS
        and any(segment.startswith(marker) for marker in CREDENTIAL_FIELD_MARKERS)
        for segment in segments
    )


def is_content_field(name: object) -> bool:
    """Whether a structured field's name says its value is user or model-visible content."""
    return field_name(name).lower() in CONTENT_FIELD_NAMES


class Redactor:
    """Redacts credentials and content from log records and Sentry events.

    `secret_values` is the set of live configured secrets to scrub from free text. It is
    snapshotted once when logging is configured rather than read per record: the
    settings object is frozen for the life of the process, so a per-record read would
    buy nothing and put a cache lookup on every log line.
    """

    def __init__(self, secret_values: Iterable[str] = ()) -> None:
        self._secret_values: tuple[str, ...] = tuple(
            sorted(
                {value for value in secret_values if len(value) >= _MIN_SECRET_LENGTH},
                key=len,
                reverse=True,
            )
        )

    def text(self, value: str) -> str:
        """Redact credential-shaped substrings from free text."""
        redacted = value
        for secret in self._secret_values:
            if secret in redacted:
                redacted = redacted.replace(secret, REDACTED)
        for pattern, replacement in _TEXT_PATTERNS:
            redacted = pattern.sub(replacement, redacted)
        return redacted

    def value(self, value: object, _depth: int = 0) -> object:
        """Redact a structured value whose own name gave no reason to redact it."""
        if _depth >= _MAX_DEPTH:
            return REDACTED
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return self.mapping(value, _depth=_depth + 1)
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self.value(item, _depth=_depth + 1) for item in value]
        if isinstance(value, BaseException):
            return self.text(f"{type(value).__name__}: {value}")
        return value

    def mapping(self, values: Mapping[Any, Any], *, _depth: int = 0) -> dict[str, Any]:
        """Redact every entry of a structured mapping by field name and by value.

        Keys are normalized with `field_name`, so a mapping an application built with enum,
        integer or `uuid.UUID` keys is walked instead of raising in the formatter, and the
        result is always JSON-serializable. Two keys that normalize to the same text become
        one field — which is what the serializer would have produced for them anyway.
        """
        if _depth >= _MAX_DEPTH:
            return {}
        redacted: dict[str, Any] = {}
        for name, value in values.items():
            key = field_name(name)
            if is_credential_field(key) or is_content_field(key):
                redacted[key] = REDACTED
            else:
                redacted[key] = self.value(value, _depth=_depth)
        return redacted

    def arguments(self, args: Sequence[object] | Mapping[Any, Any] | None) -> object:
        """Redact the `%`-style arguments carried on a log record."""
        if args is None:
            return None
        if isinstance(args, Mapping):
            return self.mapping(args)
        return tuple(self.value(arg) for arg in args)
