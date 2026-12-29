"""The invoice: a snapshot of what was sold, issued in our name with the
merchant named, never re-derived and never changed (docs/design-payments.md
§6, §6.1)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from mor.ids import (
    CountryCode,
    CreditNoteId,
    EntityCode,
    InvoiceId,
    InvoiceSeriesCode,
    TaxNumber,
)
from mor.money.currency import Currency


class InvoiceSection(StrEnum):
    """Matches the `invoice_section` enum type."""

    GOODS = "goods"  # one per order line, our fee inside
    SHIPPING = "shipping"  # one
    TAX = "tax"  # what we collect and file
    BORDER = "border"  # duty and tax paid at the border on the buyer's behalf


@dataclass(frozen=True, kw_only=True)
class InvoiceLine:
    section: InvoiceSection
    description: str
    quantity: int | None  # goods lines only
    amount_minor: int  # in the invoice's currency
    rule_text: str | None  # taxes: how the quote reached it, rate inside
    source: str | None  # taxes: where the rate came from


@dataclass(frozen=True, kw_only=True)
class Series:
    """A numbering series, as `invoice_series` holds it."""

    code: InvoiceSeriesCode
    entity: EntityCode
    prefix: str
    with_year: bool
    pad_width: int


@dataclass(frozen=True, kw_only=True)
class Invoice:
    id: InvoiceId
    number_text: str  # as printed, stored whole: `INV-2026-000001`
    issued_at: datetime
    paid_at: datetime
    currency: Currency
    total_minor: int
    seller_name: str
    seller_address: str
    seller_tax_label: str | None
    seller_tax_id: TaxNumber | None
    merchant_legal_name: str
    buyer_name: str
    buyer_line1: str
    buyer_line2: str | None
    buyer_city: str
    buyer_region: str | None
    buyer_postcode: str | None
    buyer_country: CountryCode


@dataclass(frozen=True, kw_only=True)
class CreditNote:
    """What one refund takes off an invoice. The seller, the merchant and the buyer
    are the invoice's."""

    id: CreditNoteId
    number_text: str
    issued_at: datetime
    currency: Currency
    total_minor: int
