"""Reference-manager import — Zotero, Mendeley and EndNote, into one normalised shape
(§16.1, §32.53).

Three mechanisms, one output. Zotero and Mendeley are reached over their own OAuth-
authorized Web APIs (`zotero.py`, `mendeley.py`); EndNote exposes no comparable sync API,
so its "import" is the `.ris`/`.bib`/`.xml` file a student exports from the desktop client
(`file_import.py`). Every path produces the same `ImportedEntry`, and `service.py` is the
one place that turns entries into `library_items` and `reference_import_records`,
deduplicated by DOI then by normalised title+year (§16.1) — regardless of which vendor an
entry came from.
"""

from __future__ import annotations
