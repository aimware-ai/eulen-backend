"""The route-table and OpenAPI comparison that F7's proof rests on (`tools/route_surface.py`).

The tool's whole value is that "identical" can be trusted, so these cover both directions: two
dumps of one tree compare identical, and a change to a route field, to an OpenAPI leaf, to the
order of an object's keys or to a list's length is each reported by its JSON pointer with exit 1.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tools.route_surface import REPORTED_DIFFERENCES, differences, main, served_bytes


@pytest.fixture(scope="module")
def base_dump(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("route_surface") / "base.json"
    assert main(["dump", str(out)]) == 0
    return out


def _load(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _write(path: Path, captured: dict[str, Any]) -> Path:
    path.write_text(json.dumps(captured, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def test_the_dump_flattens_included_routers(base_dump: Path) -> None:
    """A walk over `app.routes` alone would see no `/v1` route at all."""
    captured = _load(base_dump)
    paths = [row["path"] for row in captured["routes"]]

    assert any(path.startswith("/v1/") for path in paths)
    versioned = [row for row in captured["routes"] if row["path"].startswith("/v1/")]
    assert all(row["router"] != "app" for row in versioned)
    assert {row["kind"] for row in captured["routes"]} >= {"APIRoute"}


def test_the_recorded_digest_is_of_the_bytes_served(base_dump: Path) -> None:
    captured = _load(base_dump)

    digest = hashlib.sha256(served_bytes(captured["openapi"])).hexdigest()

    assert digest == captured["openapi_sha256"]


def test_two_dumps_of_one_tree_are_identical(
    base_dump: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    again = tmp_path / "again.json"
    assert main(["dump", str(again)]) == 0
    capsys.readouterr()

    assert main(["compare", str(base_dump), str(again)]) == 0
    assert capsys.readouterr().out.startswith("identical: ")


def test_a_changed_route_and_openapi_leaf_are_each_reported(
    base_dump: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = copy.deepcopy(_load(base_dump))
    changed["routes"][5]["name"] = "renamed"
    changed["openapi"]["info"]["version"] = "changed"
    head = _write(tmp_path / "head.json", changed)

    assert main(["compare", str(base_dump), str(head)]) == 1
    printed = capsys.readouterr().out

    assert "/routes/5/name: " in printed
    assert "/openapi/info/version: " in printed
    assert printed.rstrip().endswith("2 differences")


def test_key_order_counts_as_a_difference() -> None:
    """The served bytes follow key order, so a reordering is not identity."""
    found = differences({"a": 1, "b": 2}, {"b": 2, "a": 1})

    assert found == ["/: keys ['a', 'b'] -> ['b', 'a']"]


def test_a_removed_key_is_reported_once() -> None:
    assert differences({"a": 1, "b": 2}, {"a": 1}) == ["/: keys ['a', 'b'] -> ['a']"]


def test_a_route_added_or_removed_is_reported_by_length() -> None:
    found = differences({"routes": [1, 2]}, {"routes": [1, 2, 3]})

    assert found == ["/routes: length 2 -> 3"]


def test_a_value_of_another_type_is_a_difference() -> None:
    """`true` and `1` are equal in Python and different bytes in JSON."""
    assert differences({"x": True}, {"x": 1}) == ["/x: True -> 1"]
    assert differences([{"a": 1}], [[1]]) == ["/0: {'a': 1} -> [1]"]


def test_a_long_value_is_quoted_in_part() -> None:
    (line,) = differences("a" * 500, "b")

    assert line.startswith("/: 'aaa")
    assert "…" in line
    assert len(line) < 300


def test_the_report_is_capped_and_gives_the_total(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    count = REPORTED_DIFFERENCES + 7
    base = _write(tmp_path / "base.json", {"values": list(range(count))})
    head = _write(tmp_path / "head.json", {"values": [value + 1 for value in range(count)]})

    assert main(["compare", str(base), str(head)]) == 1
    lines = capsys.readouterr().out.splitlines()

    assert len(lines) == REPORTED_DIFFERENCES + 1
    assert lines[-1] == f"{count} differences"


def test_the_document_is_written_alone_naming_the_live_api(
    base_dump: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "openapi.json"

    assert main(["document", str(out)]) == 0

    written = _load(out)
    assert written.pop("servers") == [{"url": "https://api.eulen.ai"}]
    assert differences(_load(base_dump)["openapi"], written) == []
    assert "OpenAPI paths written to" in capsys.readouterr().out
    assert b"\r\n" not in out.read_bytes()
