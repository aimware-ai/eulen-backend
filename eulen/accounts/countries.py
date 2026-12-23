"""The countries Eulen is offered in: the first thing setup asks (§5.4).

One entry per country, in the order a picker lists them. A country is added here, with its flag
in the client (`public/flags/<code>.svg`), once the catalogue holds its universities; nothing else
names a country, so nothing else changes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class Country:
    """One country, by its ISO 3166-1 alpha-2 code and its name in both languages."""

    code: str
    name_en: str
    name_ar: str


COUNTRIES: Final[tuple[Country, ...]] = (Country(code="JO", name_en="Jordan", name_ar="الأردن"),)

BY_CODE: Final[Mapping[str, Country]] = {country.code: country for country in COUNTRIES}


__all__ = ["BY_CODE", "COUNTRIES", "Country"]
