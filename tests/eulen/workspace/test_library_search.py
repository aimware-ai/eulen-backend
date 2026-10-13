"""§16.1's Library search: a `%` or `_` a student typed is a character, not a wildcard.

Pure — the escaping is what the query is built from, and it is checked without a database so
the defect it fixes (a search for `100%` returning the whole Library) is caught anywhere.
"""

from __future__ import annotations

from eulen.workspace.library import _like_pattern


def test_a_plain_query_is_wrapped_in_wildcards() -> None:
    assert _like_pattern("algorithms") == "%algorithms%"


def test_a_percent_is_escaped_rather_than_matching_everything() -> None:
    assert _like_pattern("100%") == "%100\\%%"


def test_an_underscore_is_escaped_rather_than_matching_any_character() -> None:
    assert _like_pattern("a_b") == "%a\\_b%"


def test_a_backslash_is_escaped_first_so_it_cannot_escape_the_escaping() -> None:
    """`\\%` must read as a literal backslash then a literal percent, not as an escaped
    wildcard — which is why the backslash is replaced before the wildcards are."""
    assert _like_pattern("\\%") == "%\\\\\\%%"
