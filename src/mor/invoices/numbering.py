"""The numbering series, which one an invoice is numbered in, and how its
number is written (docs/design-payments.md §6). A series is plain data
here; its counter is a row of `invoice_series`, inserted on first use and
taken under its lock in `mor.invoices.store`.

To grow: a per-country series an adviser asks for is an entry in `SERIES`
and one in `SERIES_BY_COUNTRY`. Credit notes have a series of their own. A
series' code is never reused for another: its counter runs on. Issued invoices
keep the number text they were issued with, so a new format never rewrites one.
"""

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final

from mor.entity import SellingEntity
from mor.ids import CountryCode, EntityCode, InvoiceSeriesCode
from mor.invoices.records import Series


_INV = InvoiceSeriesCode("INV")
_CN = InvoiceSeriesCode("CN")

SERIES: Final = MappingProxyType[InvoiceSeriesCode, Series](
    {
        _INV: Series(
            code=_INV,
            entity=EntityCode("placeholder"),
            prefix="INV",
            with_year=True,
            pad_width=6,
        ),
        _CN: Series(
            code=_CN,
            entity=EntityCode("placeholder"),
            prefix="CN",
            with_year=True,
            pad_width=6,
        ),
    }
)

# Each entity's default series, by `SellingEntity.code`.
DEFAULT_SERIES: Final = MappingProxyType[EntityCode, InvoiceSeriesCode](
    {EntityCode("placeholder"): _INV}
)

# Each entity's series for credit notes.
CREDIT_SERIES: Final = MappingProxyType[EntityCode, InvoiceSeriesCode](
    {EntityCode("placeholder"): _CN}
)


@dataclass(frozen=True)
class SoldTo:
    entity: EntityCode  # `SellingEntity.code`
    buyer_country: CountryCode


# Where an entity needs a series of its own for a country.
# None yet (answered 19-Nov-2026: one series per entity until an adviser
# says otherwise).
SERIES_BY_COUNTRY: Final = MappingProxyType[SoldTo, InvoiceSeriesCode]({})


def series_for(entity: SellingEntity, buyer_country: CountryCode) -> InvoiceSeriesCode:
    """The one place an invoice's series is picked."""
    country_series = SERIES_BY_COUNTRY.get(SoldTo(entity.code, buyer_country))
    if country_series is not None:
        return country_series
    return DEFAULT_SERIES[entity.code]


def number_text(series: Series, number: int, issued_at: datetime) -> str:
    """`INV-2026-000001`: the prefix, the issue year if the series shows
    it, and the running number, which does not restart each year."""
    counter = str(number).zfill(series.pad_width)
    if series.with_year:
        return f"{series.prefix}-{issued_at.year}-{counter}"
    return f"{series.prefix}-{counter}"
