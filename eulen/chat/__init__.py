"""The conversation system.

§1 area 2 — §7. Established in Phase 6 (model, streaming) and Phase 9
(attachments).

Threads, the append-only message DAG and its branching, soft delete, attachments, and
reattachable streaming generation.

Two invariants from §9.3 are enforced at this layer's schema rather than by convention,
because both are session-bricking when violated: assistant `content` is `not null`, and
`reasoning_content` round-trips on every reasoning-carrying turn.

Owns `threads`, `messages`, `generations`, `message_citations`, `attachments`,
`message_attachments` (§4.2).

No code yet: Phase 1 establishes the boundary, not the contents.
"""
