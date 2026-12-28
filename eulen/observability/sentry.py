"""Sentry, with PII and credential scrubbing configured before the first deploy (§32.17).

"Before, not after" is the whole point of this module (§21.7). Eulen retains
conversations indefinitely (§4.6); an error monitor switched on first and scrubbed later
has already captured whatever the unscrubbed window caught, and no later configuration
change removes it. Scrubbing is therefore unconditional here -- there is no setting that
turns it off, and `configure_sentry` has no code path that initialises the SDK without
it.

Five independent controls, so no single mistake exposes data:

- `send_default_pii=False` stops the SDK attaching user identifiers, cookies and client
  IPs of its own accord.
- `max_request_body_size="never"` stops a request body -- a student's message -- being
  attached as context.
- `include_local_variables=False` stops an exception's stack frames carrying the local
  variables that were in scope -- a student's message, a prompt, an extracted document.
  The SDK captures them by default, and they are the one event path that arrives from
  Eulen's own code rather than from anything the scrubbers below could predict.
- `EventScrubber` applies the SDK's own recursive denylist over `extra`, `contexts`,
  request data and headers.
- `before_send` / `before_send_transaction` / `before_breadcrumb` apply Eulen's
  `Redactor` (§25.1), the *same* one the log formatter uses, to every string in the event.

The last two overlap deliberately. `EventScrubber` catches credential-shaped *keys*;
the redactor additionally catches credential-shaped *values* -- a provider key echoed
back inside an exception message has no key name to match on.

`before_send` alone would leave one event path uncovered: the SDK skips it for events
whose `type` is `transaction` and calls `before_send_transaction` instead, so a trace --
and every span's `data` inside it -- reached Sentry with no Eulen scrubbing at all when
traces were sampled. Both hooks are this one function, because the walk does not care
which shape it is given.

**Without a DSN, nothing is initialised.** That is the correct local and test default:
an error monitor that silently swallows a DSN it did not get would be indistinguishable
from one that is working.
"""

from __future__ import annotations

import logging
from typing import Any, Final

import sentry_sdk
from sentry_sdk.scrubber import DEFAULT_DENYLIST, DEFAULT_PII_DENYLIST, EventScrubber
from sentry_sdk.types import Event, Hint

from config.base import ProcessSettings
from eulen.observability.redaction import (
    REDACTED,
    Redactor,
    field_name,
    is_content_field,
    is_credential_field,
)

logger = logging.getLogger(__name__)

EULEN_DENYLIST: Final[tuple[str, ...]] = (
    "activation_key_hash",
    "device_signal",
    "provider_subject",
    "reasoning_content",
    "signal_hash",
)
"""Eulen-specific field names added to Sentry's own denylist.

Each is a real column or payload field the architecture defines whose name Sentry's
generic denylist would not match: the hashed institutional activation key (§19.6), the
abuse-correlation device and IP signals (§6.3), the identity provider's subject
(§32.67), and the model's reasoning trace (§9.3).
"""

_CONTENT_BEARING_EVENT_KEYS: Final[frozenset[str]] = frozenset(
    {"contexts", "data", "extra", "request", "tags", "vars"}
)
"""Event sections that carry Eulen's own `extra=` fields and the inbound request.

Inside these, a key named `content` or `query` is Eulen data and is redacted by name.
Outside them, the same names are Sentry's own structure -- `message`, `value` -- and
redacting them by name would erase the error itself while protecting nothing, since
§25.1 already forbids putting content into a log message or an exception string.

Two of the six are not Eulen's own sections but carry Eulen's data all the same. A
frame's `vars` is the snapshot of local variables the SDK attaches to a stack trace, and
`data` is what a breadcrumb or a span records alongside itself (an HTTP call's body, a
database statement's parameters). Both were outside every section, so a local or a
breadcrumb field named `content` was walked as a plain string -- credential-scrubbed and
otherwise sent as it was. `include_local_variables=False` above stops the first being
captured at all; naming them here is the second lock, so an SDK that ignores the option,
or a frame a caller attaches itself, still loses the value.
"""


_MAX_EVENT_DEPTH: Final = 12
"""Recursion bound for the event walk, for the same reason `redaction.py` has one: an
unbounded walk in the error path is a second failure on top of the first."""


def _scrub(node: object, redactor: Redactor, *, in_eulen_section: bool, depth: int = 0) -> Any:
    """Walk a Sentry event, redacting every string and, inside Eulen's own sections, keys.

    `in_eulen_section` is `True` once the walk has descended into one of
    `_CONTENT_BEARING_EVENT_KEYS`, and stays `True` below it.
    """
    if depth >= _MAX_EVENT_DEPTH:
        return REDACTED
    if isinstance(node, str):
        return redactor.text(node)
    if isinstance(node, dict):
        scrubbed: dict[Any, Any] = {}
        for key, value in node.items():
            # The same normalization the log formatter uses: an enum, an integer or a UUID
            # key is classified by its text rather than skipped, so a credential stored
            # under a non-string key is caught on this path exactly as it is on the other.
            name = field_name(key)
            descend_in_section = in_eulen_section or name in _CONTENT_BEARING_EVENT_KEYS
            if is_credential_field(name) or (descend_in_section and is_content_field(name)):
                scrubbed[name] = REDACTED
                continue
            scrubbed[name] = _scrub(
                value, redactor, in_eulen_section=descend_in_section, depth=depth + 1
            )
        return scrubbed
    if isinstance(node, (list, tuple, set, frozenset)):
        return [
            _scrub(item, redactor, in_eulen_section=in_eulen_section, depth=depth + 1)
            for item in node
        ]
    return node


def configure_sentry(settings: ProcessSettings, redactor: Redactor) -> bool:
    """Initialise Sentry if a DSN is configured. Returns whether it was initialised."""
    if settings.sentry_dsn is None:
        logger.info(
            "Sentry is not configured; error reporting is disabled",
            extra={"eulen_environment": settings.environment.value},
        )
        return False

    def before_send(event: Event, hint: Hint) -> Event | None:
        scrubbed: Event = _scrub(event, redactor, in_eulen_section=False)
        return scrubbed

    def before_breadcrumb(crumb: dict[str, Any], hint: Hint) -> dict[str, Any] | None:
        scrubbed: dict[str, Any] = _scrub(crumb, redactor, in_eulen_section=False)
        return scrubbed

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.environment.value,
        release=settings.sentry_release,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        send_default_pii=False,
        max_request_body_size="never",
        include_local_variables=False,
        event_scrubber=EventScrubber(
            denylist=[*DEFAULT_DENYLIST, *EULEN_DENYLIST],
            pii_denylist=list(DEFAULT_PII_DENYLIST),
            recursive=True,
        ),
        before_send=before_send,
        before_send_transaction=before_send,
        before_breadcrumb=before_breadcrumb,
    )
    return True
