"""The conversation system.

§1 area 2 — §7. Established in Phase 6 (model, streaming) and Phase 9
(attachments).

Threads, the append-only message DAG and its branching, soft delete, attachments, and
reattachable streaming generation.

Two invariants from §9.3 are enforced at this layer's schema rather than by convention,
because both are session-bricking when violated: assistant `content` is `not null`, and
`reasoning_content` round-trips on every reasoning-carrying turn.

Owns `threads`, `messages`, `generations`, `message_citations`, `attachments`,
`message_attachments`, `turn_requests`, `work_records`, `answer_feedback` (§4.2).

**`attachments` is `chat`'s table, and that is why `ingestion.py` is here** rather than
beside the book-library pipeline it shares a parse contract with (§32.28). The direction
is one-way: this package reads `knowledge`'s corpus writer and its ingestion pipeline,
and `knowledge` knows nothing about an attachment.

An attachment is **immutable and content-addressed** (§32.22): two students who upload
the same PDF share one object, and a fork references its parent's attachments rather
than copying them — which is what keeps fork-on-edit (§7.3) from multiplying a 200 MB
lecture recording by the number of times a student edited a question.
"""
