"""§16.2's targeted editing: the address, and the merge that keeps an edit an edit.

Pure. Everything here is decided before a provider is reached — a target is resolved against the
document it names, the region is what the assistant is shown and asked to answer, and the merge
puts that answer back. The two rules worth pinning are the refusals: a target that does not
address the document, and a region that answers *outside* the address it was given. The second is
the authorization boundary of a targeted edit — a student who asked for one paragraph did not ask
for the conclusion to be rewritten too — so it is refused rather than trusted.
"""

from __future__ import annotations

import pytest

from eulen.workspace.writer_content import (
    BlockRegion,
    BlockTarget,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Run,
    SheetCell,
    SheetContent,
    SheetRegion,
    SheetTab,
    SheetTarget,
    Slide,
    SlideRegion,
    SlidesContent,
    SlideTarget,
    TargetMismatchError,
    check_target,
    merge_region,
    outline,
    region_schema,
    region_source,
    serialise,
    sheet_range_cells,
)


def _paragraph(text: str) -> ParagraphBlock:
    return ParagraphBlock(type="paragraph", runs=(Run(text=text),))


def _doc() -> DocContent:
    return DocContent(
        blocks=(
            HeadingBlock(type="heading", level=1, text="Cells"),
            _paragraph("Cells divide."),
            ListBlock(type="bullet_list", items=((Run(text="one"),), (Run(text="two"),))),
        )
    )


def _deck() -> SlidesContent:
    return SlidesContent(
        slides=(Slide(title="First", bullets=("a",)), Slide(title="Second", bullets=("b",)))
    )


def _sheet() -> SheetContent:
    return SheetContent(
        sheets=(
            SheetTab(
                name="Sheet1",
                cells={"A1": SheetCell(value="x"), "B2": SheetCell(value=1, formula="=1+1")},
            ),
            SheetTab(name="Sheet2", cells={}),
        )
    )


# ------------------------------------------------------------------------------ the address ---


def test_a_range_is_expanded_in_reading_order() -> None:
    assert sheet_range_cells("B2:C3") == ("B2", "C2", "B3", "C3")


def test_a_range_survives_column_names_past_z() -> None:
    """The reason this is `openpyxl`'s parser and not this module's own arithmetic."""
    assert sheet_range_cells("Z1:AB1") == ("Z1", "AA1", "AB1")


def test_a_range_that_names_more_cells_than_the_bound_is_refused() -> None:
    with pytest.raises(TargetMismatchError):
        sheet_range_cells("A1:Z1000")


@pytest.mark.parametrize("range_", ["the second column", "A:C", "A0", "A0:B2"])
def test_a_range_that_names_no_cells_is_refused(range_: str) -> None:
    with pytest.raises(TargetMismatchError, match="not an A1 cell"):
        sheet_range_cells(range_)


def test_a_block_index_past_the_end_does_not_resolve() -> None:
    with pytest.raises(TargetMismatchError):
        check_target(_doc(), BlockTarget(index=3))


def test_a_slide_target_does_not_address_a_document() -> None:
    """`TARGET_MODEL`'s reason for existing: a region address means nothing in another editor."""
    with pytest.raises(TargetMismatchError):
        check_target(_doc(), SlideTarget(index=0))


def test_a_range_target_does_not_address_a_deck() -> None:
    with pytest.raises(TargetMismatchError):
        check_target(_deck(), SheetTarget(tab="Sheet1", range="A1"))


def test_a_tab_that_is_not_there_does_not_resolve() -> None:
    with pytest.raises(TargetMismatchError):
        check_target(_sheet(), SheetTarget(tab="Sheet9", range="A1"))


def test_the_targets_that_do_resolve_are_accepted() -> None:
    check_target(_doc(), BlockTarget(index=1))
    check_target(_deck(), SlideTarget(index=1))
    check_target(_sheet(), SheetTarget(tab="Sheet2", range="A1:B2"))
    # An empty rectangle of a real tab is a legitimate target: writing into blank cells.
    check_target(_sheet(), SheetTarget(tab="Sheet2", range="D4"))


# ------------------------------------------------------------------------------- the region ---


def test_a_doc_region_is_the_one_block() -> None:
    region = region_source(_doc(), BlockTarget(index=2))

    assert region["type"] == "bullet_list"
    assert [[run["text"] for run in item] for item in region["items"]] == [["one"], ["two"]]


def test_a_sheet_region_carries_only_the_addressed_cells_that_hold_something() -> None:
    region = region_source(_sheet(), SheetTarget(tab="Sheet1", range="A1:C1"))

    assert region == {"A1": {"value": "x", "formula": None}}


def test_the_region_schema_is_the_region_of_that_target() -> None:
    assert region_schema(BlockTarget(index=0)) is BlockRegion
    assert region_schema(SlideTarget(index=0)) is SlideRegion
    assert region_schema(SheetTarget(tab="t", range="A1")) is SheetRegion


def test_the_outline_addresses_every_unit_without_quoting_it() -> None:
    assert outline(_doc()) == (
        "0: heading(1) 'Cells'",
        "1: paragraph, 1 runs",
        "2: bullet_list, 2 items",
    )
    assert outline(_deck()) == ("0: 'First'", "1: 'Second'")
    assert outline(_sheet()) == (
        "'Sheet1': 2 cells, 1-2 columns by 1-2 rows used",
        "'Sheet2': empty",
    )


# -------------------------------------------------------------------------------- the merge ---


def test_a_block_region_replaces_one_block_and_may_become_two() -> None:
    """One edit is allowed to turn a paragraph into a paragraph and a list — that is a single
    change to one address, and the revision that results says so."""
    merged = merge_region(
        _doc(),
        BlockTarget(index=1),
        BlockRegion(
            blocks=(
                _paragraph("Cells divide by mitosis."),
                ListBlock(type="bullet_list", items=((Run(text="prophase"),),)),
            )
        ),
    )

    assert [block["type"] for block in merged["blocks"]] == [
        "heading",
        "paragraph",
        "bullet_list",
        "bullet_list",
    ]
    assert [run["text"] for run in merged["blocks"][1]["runs"]] == ["Cells divide by mitosis."]


def test_a_slide_region_replaces_one_slide_and_leaves_the_rest() -> None:
    merged = merge_region(
        _deck(), SlideTarget(index=0), SlideRegion(slides=(Slide(title="Renamed", bullets=("x",)),))
    )

    assert [slide["title"] for slide in merged["slides"]] == ["Renamed", "Second"]


def test_a_sheet_region_merges_into_the_tab() -> None:
    merged = merge_region(
        _sheet(),
        SheetTarget(tab="Sheet1", range="B2:C2"),
        SheetRegion(cells={"B2": SheetCell(value="replaced"), "C2": SheetCell(value=7)}),
    )

    # The region's cell replaces the tab's, so the formula B2 held is gone. What is stored is
    # only what the writer set — `serialise`'s own rule (§16.2) — which is why the replaced cell
    # carries no `formula` key rather than an explicit null; a later parse reads it as `None`.
    assert merged["sheets"][0]["cells"]["B2"] == {"value": "replaced"}
    assert merged["sheets"][0]["cells"]["C2"]["value"] == 7
    # An addressed cell the assistant said nothing about is left as it was.
    assert merged["sheets"][0]["cells"]["A1"]["value"] == "x"
    assert merged["sheets"][1] == {"name": "Sheet2", "cells": {}}


def test_a_tab_or_an_answer_that_holds_no_cells_merges_as_empty() -> None:
    """Neither has to say `cells` to hold none, and neither is a failure."""
    empty = SheetContent.model_validate({"sheets": [{"name": "Sheet1"}]})
    target = SheetTarget(tab="Sheet1", range="A1:B2")

    filled = merge_region(empty, target, SheetRegion(cells={"A1": SheetCell(value="new")}))
    unchanged = merge_region(_sheet(), target, SheetRegion.model_validate({}))

    assert filled["sheets"] == [{"name": "Sheet1", "cells": {"A1": {"value": "new"}}}]
    assert unchanged == serialise(_sheet())


def test_a_region_that_answers_outside_its_address_is_refused() -> None:
    """The address is the authorization for the edit. A model that writes `D1` while the target
    was `A1:B1` is editing cells the student did not name, and that is refused rather than merged.
    """
    with pytest.raises(TargetMismatchError):
        merge_region(
            _sheet(),
            SheetTarget(tab="Sheet1", range="A1:B1"),
            SheetRegion(cells={"D1": SheetCell(value="unasked")}),
        )


def test_a_region_that_answers_about_another_tab_is_refused() -> None:
    with pytest.raises(TargetMismatchError):
        merge_region(
            _sheet(),
            SheetTarget(tab="Sheet1", range="A1"),
            SheetRegion(cells={"Z1": SheetCell(value="unasked")}),
        )
