"""Credential scrubbing for text that leaves the process by a route the logging boundary does
not cover (§21.1, §32.60).

**Where this runs, stated plainly (reconciled 2026-10-10).** The product's request path does
not call it, and does not need to: the tool loop answers a failed tool with a fixed string
(`toolloop._execute`) and never renders an exception to the model, and `eulen/observability/`
redacts what reaches a handler. The caller is `tools/evidence.py`, which writes evaluation
evidence — error strings from live vendors, kept in files that are committed. The paragraphs
below describe the hazard in the form it takes if an exception's text ever *is* rendered into a
conversation, which is why the module exists and why it stays: a future caller that does that
must route it here. Until one exists, "every tool exception is scrubbed" is true because no
tool exception is shown, not because this runs.

**The half of §21.1 that the logging boundary does not cover.** `eulen/observability/`
already redacts at the logging boundary, unconditionally, so nothing reaches a handler
carrying a credential — that is §25.1 and it is done. §21.1 asks for one thing more, and it
is the thing an exception handler gets wrong: *"Every tool exception is routed through
credential scrubbing before its text can reach **the model** or a log."* A log line is not
the only place an error string lands. An external call that fails inside a turn produces
text that a tool-result message can carry straight into the context window, and the
formatter never sees it.

**Why this matters more here than in most products, stated once:** Eulen's conversations
are retained **indefinitely** (§4.6). A key echoed back inside a provider's error message
and written into a `messages` row is not a transient leak — it is a permanent record, in a
table with no purge job anywhere in this backend, that a later turn will faithfully replay
into the model's context on every subsequent request in that thread.

**It reuses the redactor rather than reimplementing it, deliberately.** Two credential
patterns that drift apart are worse than one that is imperfect: a rule added to the logging
side and forgotten here would produce an error string that is safe in Sentry and unsafe in
a student's conversation. So the same `Redactor` — the same markers, the same patterns, the
same live configured secret values — is what runs, and this module's own contribution is
the two things a redactor cannot know: that an exception's *type name and arguments* are
also text, and that a message reaching a model should say what failed without saying what
it was called with.

**A scrubbed exception still says something true.** The point is not silence. §10.11's whole
discipline is that `error` is never presented as `empty`, and an unusable error message
would push a caller toward exactly that collapse — so what comes out names the source and
the failure class and drops the payload, which is what a caller needs to record `error`
honestly and what a model needs to avoid claiming the material does not exist.
"""

from __future__ import annotations

import re
from typing import Final

from eulen.observability.redaction import REDACTED, Redactor

_QUERY_CREDENTIAL: Final = re.compile(
    r"(?i)([?&](?:api[-_]?key|access[-_]?token|auth|key|token|signature|sig|password|passwd)"
    r"=)[^&\s\"']+"
)
"""Credentials carried in a URL's query string.

The one shape `redaction._TEXT_PATTERNS` does not cover, and the shape this package meets
most: `redaction` handles bearer headers, JWTs, Stripe keys and connection-string userinfo,
none of which is how a hosted CDP endpoint or a keyed academic API presents a credential.
OpenAlex, Springer and Browserbase all put theirs in the query string, and an `httpx` error
quotes the full request URL by default — so without this the most common failure in this
package would be the one that leaks.

The value is replaced and the parameter *name* is kept, because "the API key was rejected"
and "the signature was rejected" are different diagnoses and a caller loses the distinction
if the whole pair disappears.
"""

_MAX_LENGTH: Final = 500
"""How much of a scrubbed message survives.

A bound on what an origin can put in front of the model through an error path, not a
tidiness rule. §21.3 treats externally fetched content as untrusted, and an exception
message is externally fetched content that arrives through a channel nobody thinks of as
one — a server that returns a 500 whose body is ten kilobytes of attacker-chosen text would
otherwise have that text rendered into a tool result verbatim. Five hundred characters is
past every genuine provider error and far short of a payload.
"""

TRUNCATION_NOTICE: Final = " […]"
"""Marks a message the bound above cut, so a reader knows the error was longer rather than
assuming it ended there."""


def scrub_text(text: str, redactor: Redactor) -> str:
    """One string, with credentials removed and its length bounded.

    Query-string credentials first, then the shared redactor. The order matters: the
    redactor's live-secret substring pass replaces a configured value wherever it appears,
    and running it first would leave a `?api_key=[redacted]` pair that this pattern then
    matches again to no effect — harmless, but it would mean two rules describing one
    replacement and no way to tell which one fired.
    """
    scrubbed = redactor.text(_QUERY_CREDENTIAL.sub(rf"\1{REDACTED}", text))
    if len(scrubbed) <= _MAX_LENGTH:
        return scrubbed
    return scrubbed[:_MAX_LENGTH] + TRUNCATION_NOTICE


def scrub_exception(error: BaseException, redactor: Redactor) -> str:
    """What a failed external call may say, in front of a model or in a log (§21.1).

    The exception's type is kept and its rendered arguments are scrubbed. Keeping the type
    is not a leak and is most of the diagnostic value: `TimeoutError` and
    `SSRFRejectedError` are different operational facts, and a caller that could not tell
    them apart would be unable to decide whether the rung is slow or the URL was hostile.

    **Never the traceback**, which is why this takes an exception rather than formatting
    one. A traceback carries local variable repr's in some formatters and file paths in all
    of them; §21.2's no-internal-disclosure rule means neither belongs anywhere a model can
    read it, and `logger.warning(..., exc_info=True)` already puts the full trace where it
    belongs — behind the logging boundary, which redacts it.
    """
    rendered = str(error).strip()
    if not rendered:
        return type(error).__name__
    return f"{type(error).__name__}: {scrub_text(rendered, redactor)}"


__all__ = ["TRUNCATION_NOTICE", "scrub_exception", "scrub_text"]
