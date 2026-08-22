"""The contextual memory layer.

§1 area 5 — §11. Established in Phase 6.

What Eulen remembers about a student across sessions, and the lifecycle that decides
whether a candidate is added, updated, deleted or ignored.

The write path is an explicit security boundary (§11.8, §21.5): externally fetched
content is never a memory-extraction candidate, because memory poisoning produces slow
behavioural drift rather than the immediate anomaly ordinary injection defences catch.

No code yet: Phase 1 establishes the boundary, not the contents.
"""
