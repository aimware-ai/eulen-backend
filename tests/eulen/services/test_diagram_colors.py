"""Eulen's chart and diagram colors, measured (`eulen-frontend` `docs/design/06-color.md` §5).

The constants live in `eulen/services/diagrams.py`, equal to the spec's values by rule (the
two are changed together); this measures them against the floors the spec states, so a value
that would fall short of one fails here rather than in a student's chart:

- every series, and every chart role, against the background it is drawn on, in every
  appearance — WCAG 2's relative luminance, 3:1 for marks (1.4.11) and the more-contrast 7:1
  for text, because a chart image cannot see the contrast preference;
- neighbouring series against each other, in OKLab (Euclidean distance ×100), with normal
  vision and under protanopia and deuteranopia simulated with Machado, Oliveira & Fernandes
  (2009) at severity 1.0;
- every series against every semantic state color of its scheme, so a series never reads as
  failure, warning, success or information.

The arithmetic is written out here — sRGB linearisation, WCAG luminance, Björn Ottosson's
OKLab matrices and Machado's transforms — rather than imported, so the measurement does not
depend on the code it measures.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import astuple

import pytest

from eulen.services import diagrams

# --------------------------------------------------------------- the measurement ---


def _linear(colour: str) -> tuple[float, float, float]:
    channels = (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return r, g, b


def _luminance(colour: str) -> float:
    r, g, b = _linear(colour)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    """WCAG 2's contrast ratio."""
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _oklab(r: float, g: float, b: float) -> tuple[float, float, float]:
    long = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    medium = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    short = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    lc, mc, sc = (math.copysign(abs(v) ** (1 / 3), v) for v in (long, medium, short))
    return (
        0.2104542553 * lc + 0.7936177850 * mc - 0.0040720468 * sc,
        1.9779984951 * lc - 2.4285922050 * mc + 0.4505937099 * sc,
        0.0259040371 * lc + 0.7827717662 * mc - 0.8086757660 * sc,
    )


_MACHADO: dict[str, tuple[tuple[float, float, float], ...]] = {
    "protanopia": (
        (0.152286, 1.052583, -0.204868),
        (0.114503, 0.786281, 0.099216),
        (-0.003882, -0.048116, 1.051998),
    ),
    "deuteranopia": (
        (0.367322, 0.860646, -0.227968),
        (0.280085, 0.672501, 0.047413),
        (-0.011820, 0.042940, 0.968881),
    ),
}


def _seen(colour: str, deficiency: str | None) -> tuple[float, float, float]:
    rgb = _linear(colour)
    if deficiency is not None:
        r, g, b = (
            min(max(row[0] * rgb[0] + row[1] * rgb[1] + row[2] * rgb[2], 0.0), 1.0)
            for row in _MACHADO[deficiency]
        )
        rgb = (r, g, b)
    return _oklab(*rgb)


def distance(a: str, b: str, deficiency: str | None = None) -> float:
    """OKLab distance ×100, as seen with normal vision or with `deficiency` simulated."""
    return 100 * math.dist(_seen(a, deficiency), _seen(b, deficiency))


def cvd_distance(a: str, b: str) -> float:
    """The smaller of the two distances under protanopia and deuteranopia."""
    return min(distance(a, b, "protanopia"), distance(a, b, "deuteranopia"))


def hue(colour: str) -> float:
    _, a, b = _oklab(*_linear(colour))
    return math.degrees(math.atan2(b, a)) % 360


def chroma(colour: str) -> float:
    _, a, b = _oklab(*_linear(colour))
    return math.hypot(a, b)


# ------------------------------------------------------------ the reference values ---

SEMANTIC: dict[diagrams.Appearance, tuple[str, ...]] = {
    "light": ("#2B7440", "#895709", "#BA2B28", "#046F87", "#FEBC2E"),
    "dark": ("#76CF8A", "#F1BF5B", "#F6857A", "#71C5DF", "#FEBC2E"),
    "light_more_contrast": ("#115126", "#6E4108", "#8A1616", "#0C4B5C", "#FEBC2E"),
    "dark_more_contrast": ("#9CE6AB", "#F9D280", "#FBB7AF", "#9DDCF1", "#FEBC2E"),
}
"""`06-color.md` §2: success, warning, failure and information foregrounds (which are also
their solids), and the warning solid, Amber Gold. Kept here and not in `diagrams.py`: the
renderer draws none of them, and they exist in this repository only to be stayed clear of."""

SEMANTIC_HUES: tuple[float, ...] = (27.0, 65.0, 70.0, 82.5, 85.0, 150.0, 220.0)
"""Their OKLCH hues: failure 27, warning 65–85 across the appearances, success 150,
information 220 (`06-color.md` §2)."""

SCHEME_APPEARANCES: dict[diagrams.ColorScheme, tuple[diagrams.Appearance, ...]] = {
    "light": ("light", "light_more_contrast"),
    "dark": ("dark", "dark_more_contrast"),
}
"""The appearances a chart's colors for one scheme are shown in: an image matches the scheme
and never the contrast preference, so both contrast levels see the same chart."""

SCHEMES = tuple(SCHEME_APPEARANCES)

SEMANTIC_FLOOR = 15.0
"""The least OKLab distance (×100) from any series to any semantic color of its scheme — the
same distance this method asks of neighbouring series for normal vision, so a series is at
least as far from a state as it is from the series beside it (`06-color.md` §5.1)."""


def _backgrounds(scheme: diagrams.ColorScheme) -> list[str]:
    return [diagrams.NEUTRALS[appearance].background for appearance in SCHEME_APPEARANCES[scheme]]


def _ring(series: tuple[str, ...]) -> list[tuple[str, str]]:
    """Every pair of series that can touch: each beside the next, and the last beside the
    first, as a pie's ring closes and as the slots come round again."""
    return list(zip(series, series[1:] + series[:1], strict=True))


# ----------------------------------------------------------------------- the series ---


def test_royal_blue_leads_the_series() -> None:
    """The chart is Eulen's own drawing, so its first series is the brand color: Royal Blue
    itself in light, and a step of the same hue in dark (`06-color.md` §5.1)."""
    light, dark = diagrams.CHART_COLORS["light"].series[0], diagrams.CHART_COLORS["dark"].series[0]

    assert light == "#0035D0"
    assert abs(hue(dark) - hue(light)) < 5


def test_there_are_six_slots_in_both_schemes() -> None:
    assert diagrams.CHART_SLOTS == 6
    assert len(diagrams.CHART_COLORS["dark"].series) == diagrams.CHART_SLOTS


@pytest.mark.parametrize("scheme", SCHEMES)
def test_every_series_clears_three_to_one_on_its_background(scheme: diagrams.ColorScheme) -> None:
    """WCAG 1.4.11's 3:1 for a graphical object, against the background in both contrast
    levels — the dark more-contrast background is darker still, so it is measured too."""
    for colour in diagrams.CHART_COLORS[scheme].series:
        for background in _backgrounds(scheme):
            assert contrast(colour, background) >= 3.0, (colour, background)


@pytest.mark.parametrize("scheme", SCHEMES)
def test_neighbouring_series_are_clearly_different(scheme: diagrams.ColorScheme) -> None:
    """Normal vision at 15 or more, and 8 or more under protanopia and deuteranopia, for every
    pair that can touch (`06-color.md` §5.1)."""
    for a, b in _ring(diagrams.CHART_COLORS[scheme].series):
        assert distance(a, b) >= 15.0, (a, b)
        assert cvd_distance(a, b) >= 8.0, (a, b)


@pytest.mark.parametrize("scheme", SCHEMES)
def test_any_two_series_are_told_apart(scheme: diagrams.ColorScheme) -> None:
    """Two series that never touch still meet in the legend; 10 or more with normal vision for
    every pair, the legend's markers and order carrying the rest."""
    for a, b in itertools.combinations(diagrams.CHART_COLORS[scheme].series, 2):
        assert distance(a, b) >= 10.0, (a, b)


@pytest.mark.parametrize("scheme", SCHEMES)
def test_the_slot_that_closes_a_pie_stays_clear_of_both_its_neighbours(
    scheme: diagrams.ColorScheme,
) -> None:
    """A pie of one slice more than a whole round of slots ends beside its first slice; the
    last slice takes `_WRAP_SLOT` instead of the first slot. It clears normal vision's 15 against
    the slot before it and the first slot, and the 6 floor under color-vision deficiency, which
    the two-pixel gap between slices and the slice's texture back up (`06-color.md` §5.3)."""
    series = diagrams.CHART_COLORS[scheme].series
    closing = series[diagrams._WRAP_SLOT]

    for neighbour in (series[0], series[-1]):
        assert distance(closing, neighbour) >= 15.0
        assert cvd_distance(closing, neighbour) >= 6.0


@pytest.mark.parametrize("scheme", SCHEMES)
def test_no_series_reads_as_a_state(scheme: diagrams.ColorScheme) -> None:
    """Every series is at least `SEMANTIC_FLOOR` from every semantic color of its scheme, in
    both contrast levels, and its hue at least 30° from every state's: no red, amber, green or
    cyan series."""
    semantic = {
        colour for appearance in SCHEME_APPEARANCES[scheme] for colour in SEMANTIC[appearance]
    }
    for colour in diagrams.CHART_COLORS[scheme].series:
        nearest = min(distance(colour, state) for state in semantic)
        assert nearest >= SEMANTIC_FLOOR, (colour, nearest)
        assert chroma(colour) >= 0.09
        for state_hue in SEMANTIC_HUES:
            gap = abs(hue(colour) - state_hue)
            assert min(gap, 360 - gap) >= 30.0, (colour, state_hue)


@pytest.mark.parametrize("scheme", SCHEMES)
def test_every_series_is_in_srgb_and_spelled_as_the_spec_spells_it(
    scheme: diagrams.ColorScheme,
) -> None:
    """Six-digit, upper-case hex: the form `06-color.md` writes every value in, so the two
    can be compared by eye and by search."""
    for colour in diagrams.CHART_COLORS[scheme].series:
        assert len(colour) == 7 and colour.startswith("#")
        assert colour[1:] == colour[1:].upper()
        int(colour[1:], 16)


# ----------------------------------------------------------------- the chart roles ---


@pytest.mark.parametrize("scheme", SCHEMES)
def test_chart_text_clears_the_more_contrast_floor(scheme: diagrams.ColorScheme) -> None:
    """Title, axis numbers, category labels and legend text at 7:1 in both contrast levels:
    the image cannot switch to stronger text when the device asks for it, so its text is
    already the stronger text."""
    colors = diagrams.CHART_COLORS[scheme]
    for background in _backgrounds(scheme):
        assert contrast(colors.title, background) >= 7.0
        assert contrast(colors.label, background) >= 7.0


@pytest.mark.parametrize("scheme", SCHEMES)
def test_the_axis_clears_the_graphics_floor(scheme: diagrams.ColorScheme) -> None:
    """The zero line a bar grows from is part of reading the bar, so it is held to 3:1; the
    gridlines are a recessive aid, the hairline token, and are not."""
    colors = diagrams.CHART_COLORS[scheme]
    for background in _backgrounds(scheme):
        assert contrast(colors.axis, background) >= 3.0


@pytest.mark.parametrize("scheme", SCHEMES)
def test_every_chart_role_but_the_series_is_a_neutral_token(scheme: diagrams.ColorScheme) -> None:
    """The series are the only values new to the spec (`06-color.md` §5.2)."""
    colors = diagrams.CHART_COLORS[scheme]
    neutral = {
        value
        for appearance in SCHEME_APPEARANCES[scheme]
        for value in astuple(diagrams.NEUTRALS[appearance])
    }

    assert {colors.title, colors.label, colors.gridline, colors.axis, colors.surface} <= neutral


# --------------------------------------------------------------------- Mermaid ---

APPEARANCES: tuple[diagrams.Appearance, ...] = (
    "light",
    "dark",
    "light_more_contrast",
    "dark_more_contrast",
)


def _theme(appearance: diagrams.Appearance) -> dict[str, object]:
    variables = diagrams.MERMAID_APPEARANCES[appearance]["themeVariables"]
    assert isinstance(variables, dict)
    return variables


def test_there_is_a_mermaid_configuration_for_every_appearance() -> None:
    assert tuple(diagrams.MERMAID_APPEARANCES) == APPEARANCES
    assert diagrams.MERMAID_CONFIG is diagrams.MERMAID_APPEARANCES["light"]


@pytest.mark.parametrize("appearance", APPEARANCES)
def test_every_mermaid_color_is_one_of_its_appearances_neutrals(
    appearance: diagrams.Appearance,
) -> None:
    """A diagram is structure, drawn in the neutrals alone; no theme variable is a hue."""
    neutral = set(astuple(diagrams.NEUTRALS[appearance]))
    colors = {value for value in _theme(appearance).values() if isinstance(value, str)} - {
        diagrams._MERMAID_FONT_FAMILY
    }

    assert colors and colors <= neutral, colors - neutral


@pytest.mark.parametrize("appearance", APPEARANCES)
def test_mermaids_pairings_clear_their_floors(appearance: diagrams.Appearance) -> None:
    """Node text on a node, a label on the page, and every line and outline against the page:
    4.5:1 for text (7:1 in more contrast), 3:1 for graphics."""
    theme = _theme(appearance)
    text_floor = 7.0 if appearance.endswith("more_contrast") else 4.5

    def ratio(a: str, b: str) -> float:
        return contrast(str(theme[a]), str(theme[b]))

    assert ratio("nodeTextColor", "mainBkg") >= text_floor
    assert ratio("textColor", "background") >= text_floor
    assert ratio("noteTextColor", "noteBkgColor") >= text_floor
    assert ratio("signalTextColor", "background") >= text_floor
    assert ratio("sequenceNumberColor", "signalColor") >= text_floor
    for line in ("lineColor", "nodeBorder", "clusterBorder", "actorLineColor", "signalColor"):
        assert ratio(line, "background") >= 3.0, line


def test_dark_appearances_tell_mermaid_they_are_dark() -> None:
    assert [_theme(appearance)["darkMode"] for appearance in APPEARANCES] == [
        False,
        True,
        False,
        True,
    ]


@pytest.mark.parametrize("appearance", APPEARANCES)
def test_every_appearance_carries_the_forced_colors_stylesheet(
    appearance: diagrams.Appearance,
) -> None:
    css = diagrams.MERMAID_APPEARANCES[appearance]["themeCSS"]

    assert isinstance(css, str)
    assert css.endswith(diagrams._MERMAID_FORCED_COLORS)
    assert f"marker.er circle{{fill:{diagrams.NEUTRALS[appearance].background}}}" in css
