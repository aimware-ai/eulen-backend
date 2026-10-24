"""`default_third_party_variable`: the one seam where `config/` writes a dependency's own
variable, and the shapes an operator can present it with.

`tiktoken` reads `TIKTOKEN_CACHE_DIR` itself, so the value it will see is not the value a
setting validator would have seen. Two of these cases are the ones that used to fail
silently: an empty variable takes `tiktoken`'s "no cache directory" branch *before* its own
integrity check, and a value wrapped in whitespace names no directory either — both turn a
deployed process into a downloader, which is what the packaged cache exists to prevent.
"""

from __future__ import annotations

import logging
import os

import pytest

import config
from config import default_third_party_variable

VARIABLE = "EULEN_THIRD_PARTY_PROBE"
"""A name in the shape a dependency uses, so the test never touches a variable a library
reads while the suite is running."""

PACKAGED = "/srv/eulen/tokenizer_cache"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every case starts from "the operator said nothing at all"."""
    monkeypatch.delenv(VARIABLE, raising=False)


def test_an_operators_own_value_is_honoured_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seam exists to default a variable, not to override one."""
    monkeypatch.setenv(VARIABLE, "/data/cache")

    assert default_third_party_variable(VARIABLE, PACKAGED) == "/data/cache"
    assert os.environ[VARIABLE] == "/data/cache"


def test_an_unset_variable_is_pointed_at_the_packaged_directory() -> None:
    """Silently, because an operator who said nothing has nothing to be warned about."""
    assert default_third_party_variable(VARIABLE, PACKAGED) == PACKAGED
    assert os.environ[VARIABLE] == PACKAGED


def test_a_blank_variable_falls_back_to_the_packaged_directory_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An explicit empty value is a mistake, not an instruction: `tiktoken` would take it
    as "no cache" and skip the integrity check that makes the packaged cache safe."""
    monkeypatch.setenv(VARIABLE, "")

    with caplog.at_level(logging.WARNING, logger=config.__name__):
        assert default_third_party_variable(VARIABLE, PACKAGED) == PACKAGED

    assert os.environ[VARIABLE] == PACKAGED
    assert "blank" in caplog.text
    record = caplog.records[-1]
    assert record.__dict__["variable"] == VARIABLE
    assert record.__dict__["effective_value"] == PACKAGED


def test_a_variable_of_nothing_but_whitespace_takes_the_blank_path(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`"   "` is blank once stripped, not a directory named three spaces.

    It reached the blank branch only because the value is stripped *before* the emptiness
    is judged; a test of emptiness that ran on the raw value would have written
    `"   "` back and left `tiktoken` creating a directory with that name."""
    monkeypatch.setenv(VARIABLE, "   ")

    with caplog.at_level(logging.WARNING, logger=config.__name__):
        assert default_third_party_variable(VARIABLE, PACKAGED) == PACKAGED

    assert os.environ[VARIABLE] == PACKAGED
    assert "blank" in caplog.text
    record = caplog.records[-1]
    assert record.__dict__["variable"] == VARIABLE
    assert record.__dict__["effective_value"] == PACKAGED


def test_surrounding_whitespace_is_stripped_and_written_back_stripped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A value of " /data/cache " names no directory; the library would create one called
    that, spaces included, and the packaged cache would never be found."""
    monkeypatch.setenv(VARIABLE, "  /data/cache\t")

    with caplog.at_level(logging.WARNING, logger=config.__name__):
        assert default_third_party_variable(VARIABLE, PACKAGED) == "/data/cache"

    assert os.environ[VARIABLE] == "/data/cache"
    assert caplog.records == []
