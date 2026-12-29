"""Chinese characters a conversation does not hold, in the one-line values written after an
answer: its thread's title and the questions beneath it (§32.154).

Each has a fallback of its own and takes it instead of a rewriting call: a thread stays untitled,
a question is not shown. What counts as stray is held without a database in
`test_script_guard_whole.py`; these hold what only a real thread can, that nothing stray is
stored and that a term the person wrote themself still names their thread.
"""

from __future__ import annotations

import httpx2
import pytest
from fastapi import FastAPI

from eulen.chat import jobs
from eulen.chat.models import Thread
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_follow_up_jobs import _answered, _provider
from tests.eulen.chat.test_jobs import TOKEN, _ctx, _title_after, _transport, _turn

pytestmark = pytest.mark.usefixtures("api_app")


async def test_a_title_in_chinese_the_conversation_does_not_hold_is_not_kept(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    runtime = install(api_app, _transport("细胞分裂 explained"))
    thread_id, message_id = await _turn(api, identity, "what is mitosis?")

    assert await _title_after(runtime, message_id) == "unusable"

    async with runtime.database.session() as session:
        thread = await session.get(Thread, thread_id)
        assert thread is not None
        assert thread.title_generated is False
        assert "细胞分裂" not in (thread.title or "")


async def test_a_term_the_person_wrote_themself_still_names_their_thread(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    runtime = install(api_app, _transport("回潮 explained"))
    thread_id, message_id = await _turn(api, identity, "what does 回潮 mean in tea making?")

    assert await _title_after(runtime, message_id) == "titled"

    async with runtime.database.session() as session:
        thread = await session.get(Thread, thread_id)
        assert thread is not None
        assert (thread.title, thread.title_generated) == ("回潮 explained", True)


async def test_a_question_in_chinese_the_exchange_does_not_hold_is_not_put_beneath_the_answer(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    respond, _ = _provider(["How is 熵 measured?", "Why does entropy always increase?"])
    runtime = install(api_app, respond)
    thread_id, _, answer_id = await _answered(api, identity)

    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "written"

    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    [_, answer] = read.json()["messages"]
    assert answer["follow_ups"] == ["Why does entropy always increase?"]
