"""What a request is read as (§16.7): what is accepted, what is refused by name, and the same bytes
for the same request however it was sent."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any, Final

import pytest

from eulen.accounts.kit_keys import KitPrincipal
from eulen.kit import chat_completions, messages, responses
from eulen.kit.asks import Ask
from eulen.kit.envelopes import RefusedError
from tests.eulen.kit.conftest import Kit
from tests.eulen.kit.test_surface import _rows

Reader = Callable[[dict[str, Any]], Ask]

SAID: Final = [{"role": "user", "content": "How does a cell divide?"}]
READERS: Final = {
    "chat completions": (chat_completions.read, {"model": "eulen", "messages": SAID}),
    "responses": (responses.read, {"model": "eulen", "input": SAID}),
    "messages": (messages.read, {"model": "eulen", "max_tokens": 100, "messages": SAID}),
}
EVERY: Final = pytest.mark.parametrize(("read", "body"), list(READERS.values()), ids=list(READERS))
SURROGATE: Final = "\ud83d"


class TestTools:
    @EVERY
    @pytest.mark.parametrize("choice", ["auto", "none", {"type": "auto"}, {"type": "none"}])
    def test_leaving_the_choice_to_eulen_is_accepted(
        self, read: Reader, body: dict[str, Any], choice: Any
    ) -> None:
        assert read(body | {"tool_choice": choice}).question

    @EVERY
    @pytest.mark.parametrize(
        "choice",
        [
            "required",
            {"type": "any"},
            {"type": "tool", "name": "web_search"},
            {"type": "function", "function": {"name": "f"}},
            {"type": "web_search"},
        ],
    )
    def test_requiring_one_is_refused(
        self, read: Reader, body: dict[str, Any], choice: Any
    ) -> None:
        with pytest.raises(RefusedError, match="none can be required") as refused:
            read(body | {"tool_choice": choice})
        assert refused.value.fault.param == "tool_choice"

    @EVERY
    def test_a_server_to_reach_is_refused(self, read: Reader, body: dict[str, Any]) -> None:
        servers = [{"type": "url", "url": "https://x.test", "name": "x"}]
        with pytest.raises(RefusedError, match="mcp_servers"):
            read(body | {"mcp_servers": servers})


class TestWhatCannotBeWrittenBack:
    """Half a character cannot be sent in an answer, so it is refused before any work begins."""

    @pytest.mark.parametrize(
        "extra",
        [
            {"metadata": {"a": SURROGATE}},
            {"metadata": {SURROGATE: "a"}},
            {"reasoning": {"effort": SURROGATE}},
            {"eulen": {SURROGATE: 1}},
            {"eulen": {"skills": [SURROGATE]}},
            {"previous_response_id": f"resp_{SURROGATE}"},
            {"model": f"eulen{SURROGATE}"},
            {"input": [{"role": "user", "content": [{"type": SURROGATE}]}]},
            {
                "input": [
                    {
                        "role": "user",
                        "content": [{"type": "input_file", "file_id": f"file-{SURROGATE}"}],
                    }
                ]
            },
        ],
        ids=lambda extra: next(iter(extra)),
    )
    async def test_it_is_refused_and_nothing_is_asked(
        self, kit: Kit, extra: dict[str, Any]
    ) -> None:
        answer = await kit.http.post(
            "/kit/v1/responses",
            headers=kit.headers | {"content-type": "application/json"},
            content=json.dumps({"model": "eulen", "input": "Hi there"} | extra),
        )
        assert answer.status_code in (400, 404), answer.text
        assert kit.model.streamed == []
        assert [row.turn_request_id for row in await _rows(kit)] in ([], [None])

    async def test_a_body_nested_past_reading_is_refused(self, kit: Kit) -> None:
        for path in ("chat/completions", "responses", "messages", "messages/count_tokens"):
            for content in ("[" * 200_000, '{"a":' * 100_000):
                answer = await kit.http.post(
                    f"/kit/v1/{path}", content=content, headers=kit.headers
                )
                assert answer.status_code == 400, answer.text


class TestDocumentsAreCounted:
    def test_those_sent_as_text_too(self) -> None:
        """A citation names a document by its place among all of them."""
        pdf = {
            "type": "base64",
            "media_type": "application/pdf",
            "data": base64.b64encode(b"x").decode(),
        }
        picture = pdf | {"media_type": "image/png"}
        ask = messages.read(
            {
                "model": "eulen",
                "max_tokens": 10,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "document",
                                "source": {"type": "content", "content": "words"},
                            },
                            {"type": "image", "source": picture},
                            {"type": "document", "source": pdf},
                        ],
                    },
                    {"role": "assistant", "content": "Yes."},
                    {
                        "role": "user",
                        "content": [
                            {"type": "document", "source": pdf},
                            {"type": "text", "text": "And this?"},
                        ],
                    },
                ],
            }
        )
        assert messages.documents_of(ask.all_files) == {1: 1, 2: 2}


class TestTheSameRequest:
    @EVERY
    def test_however_it_is_to_be_delivered(self, read: Reader, body: dict[str, Any]) -> None:
        asked = read(body).asked()
        assert read(body | {"stream": True}).asked() == asked
        assert read(body | {"max_tokens": 7}).asked() == asked

    @EVERY
    @pytest.mark.parametrize(
        "other",
        [{"model": "eulen-writer"}, {"eulen": {"skills": ["concise"]}}],
        ids=["another experience", "another way of answering"],
    )
    def test_is_not_another(
        self, read: Reader, body: dict[str, Any], other: dict[str, Any]
    ) -> None:
        assert read(body | other).asked() != read(body).asked()

    def test_what_is_kept_of_it_says_nothing(self) -> None:
        """Without the key's secret, which Eulen does not keep, a guess cannot be tested."""
        nobody: Any = None
        first, second = (KitPrincipal(nobody, nobody, secret) for secret in "ab")
        assert first.seal(b"How?") == first.seal(b"How?") != first.seal(b"Why?")
        assert first.seal(b"How?") != second.seal(b"How?")
        assert "secret" not in repr(first)
