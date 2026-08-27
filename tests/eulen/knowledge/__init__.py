"""Tests for §10 — retrieval, grounding and the citation guarantee.

Four of §29.2's non-optional tests live here or are asserted from here:

| Test | Guards |
|---|---|
| `test_citations.py` | A fabricated quote is caught and never reaches a student (§10.12) |
| `test_licence_gate.py` | An uncleared corpus document can never be returned (§10.3.1) |
| `test_evaluation.py` | Per-language retrieval scores, reported separately (§10.13) |
| `test_geometry.py` | A bbox survives the transform, rotation and crop included (§10.4) |
"""
