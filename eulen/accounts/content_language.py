"""`Content-Language` on the responses that carry text this backend resolved into a language.

Every user-visible string the backend writes exists in English and Arabic (§22.1), and a
response picks one: the account's `users.preferred_language` once the account is known, or
`Accept-Language` before that (`errors.handle_api_error`). The two can differ from the language
a client's interface is in — a student whose account reads Arabic, on a device set to English —
and a client that shows the text has to know which it got to set its language and direction.
Guessing from the letters would be the client inventing a fact the server already holds.

**Named only where it is true, and by the site that knows.** The header is set by the handler
that resolved the text, to the languages that text is actually in, never by a middleware for
every response: a body of ids and numbers has no language, and a reference name that falls back
to English for an Arabic reader is English (`reference.display_language`). A response holding
text in both languages names both. Sent only for text this backend resolved from its own
bilingual copy or curated bilingual rows; text a student wrote, or a model generated, is not
resolved into a language here and is not described by it.

Exposed to browsers through the CORS policy (`eulen.security.headers`), so a web client can
read it.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from starlette.datastructures import MutableHeaders

from eulen.accounts.models import Language

CONTENT_LANGUAGE: Final = "Content-Language"


def content_language(languages: Iterable[Language]) -> str | None:
    """The header's value for text in `languages`, or `None` when there is none.

    Sorted, so the same languages always read the same, and each named once.
    """
    named = sorted({language.value for language in languages})
    return ", ".join(named) if named else None


def mark(headers: MutableHeaders, languages: Iterable[Language]) -> None:
    """Sets `Content-Language` on `headers` to `languages`; leaves it unset when there are none."""
    value = content_language(languages)
    if value is not None:
        headers[CONTENT_LANGUAGE] = value
