"""The invoice, drawn from its rows by one function: as a page
(`/o/{token}/invoice`) and, through WeasyPrint, as a PDF
(docs/design-payments.md §6). Never re-derived from the quote. A credit note is
drawn the same way (docs/design-refunds.md §6).

What a tax invoice must show per country, and in which words, waits for
an adviser (§9): the fields are here, the wording is a placeholder.
"""

from types import MappingProxyType
from typing import Final

from conventions_core.dates import nato_date
from html_builder import (
    Child,
    Html,
    address,
    article,
    body,
    dd,
    div,
    dl,
    document,
    dt,
    h1,
    h2,
    head,
    html,
    link,
    meta,
    p,
    section,
    span,
    table,
    tbody,
    td,
    tfoot,
    th,
    thead,
    title,
    tr,
)

from mor.invoices.records import CreditNote, Invoice, InvoiceLine, InvoiceSection
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.web.staff_layout import STATIC_DIR, amount_text, money_text, static_url


INVOICE_CSS = STATIC_DIR / "css" / "invoice.css"

SECTION_HEADINGS: Final = MappingProxyType[InvoiceSection, str | None](
    {
        InvoiceSection.GOODS: None,
        InvoiceSection.SHIPPING: None,
        InvoiceSection.TAX: "Tax",
        InvoiceSection.BORDER: "Duties and taxes paid at the border on your behalf",
    }
)


def _row(line: InvoiceLine, currency: Currency) -> Html:
    description: list[Child] = [line.description]
    if line.rule_text is not None:
        description.append(span({"class": "rule"}, line.rule_text))
    return tr(
        {},
        td({}, description),
        td({"class": "num"}, "" if line.quantity is None else str(line.quantity)),
        td({"class": "num"}, amount_text(line.amount_minor, currency)),
    )


def _address(lines: list[str | None]) -> Html:
    shown: list[Child] = []
    for text in lines:
        if text:
            shown.append(span({}, text))
    return address({}, shown)


def _lines(lines: tuple[InvoiceLine, ...], total_label: str, total: Money) -> Html:
    rows: list[Child] = []
    for part in InvoiceSection:
        heading = SECTION_HEADINGS[part]
        in_section: list[Child] = []
        for line in lines:
            if line.section == part:
                in_section.append(_row(line, total.currency))
        if not in_section:
            continue
        if heading is not None:
            rows.append(tr({"class": "section"}, th({"colspan": "3"}, heading)))
        rows.extend(in_section)
    return table(
        {"class": "lines"},
        thead(
            {},
            tr(
                {},
                th({}, "Description"),
                th({"class": "num"}, "Qty"),
                th({"class": "num"}, f"Amount ({total.currency.value})"),
            ),
        ),
        tbody({}, rows),
        tfoot(
            {},
            tr(
                {"class": "total"},
                th({"colspan": "2"}, total_label),
                td({"class": "num"}, money_text(total)),
            ),
        ),
    )


def _parties(tax_invoice: Invoice) -> Html:
    registration: Child = None
    if tax_invoice.seller_tax_label is not None:
        registration = p(
            {}, f"{tax_invoice.seller_tax_label}: {tax_invoice.seller_tax_id}"
        )
    buyer = tax_invoice.buyer
    return section(
        {"class": "parties"},
        div(
            {},
            h2({}, "Seller"),
            _address([tax_invoice.seller_name, tax_invoice.seller_address]),
            registration,
            # "Co., Ltd." ends the sentence itself.
            p({}, f"Sold on behalf of {tax_invoice.merchant_legal_name.rstrip('.')}."),
        ),
        div(
            {},
            h2({}, "Buyer"),
            _address(
                [
                    buyer.name,
                    buyer.line1,
                    buyer.line2,
                    buyer.city,
                    buyer.region,
                    buyer.postcode,
                    str(buyer.country),
                ]
            ),
        ),
    )


def invoice_body(tax_invoice: Invoice) -> Html:
    return article(
        {"class": "invoice"},
        h1({}, "Invoice ", tax_invoice.number_text),
        dl(
            {"class": "facts"},
            dt({}, "Invoice number"),
            dd({}, tax_invoice.number_text),
            dt({}, "Date of issue"),
            dd({}, nato_date(tax_invoice.issued_at.date())),
            dt({}, "Paid"),
            dd({}, nato_date(tax_invoice.paid_at.date())),
        ),
        _parties(tax_invoice),
        _lines(
            tax_invoice.lines,
            "Total paid",
            Money(tax_invoice.total_minor, tax_invoice.currency),
        ),
        p(
            {"class": "note"},
            "Item prices include our fees. Nothing more is due on delivery.",
        ),
    )


def credit_note_body(note: CreditNote, tax_invoice: Invoice) -> Html:
    return article(
        {"class": "invoice"},
        h1({}, "Credit note ", note.number_text),
        dl(
            {"class": "facts"},
            dt({}, "Credit note number"),
            dd({}, note.number_text),
            dt({}, "Date of issue"),
            dd({}, nato_date(note.issued_at.date())),
            dt({}, "For invoice"),
            dd(
                {},
                f"{tax_invoice.number_text} of"
                f" {nato_date(tax_invoice.issued_at.date())}",
            ),
        ),
        _parties(tax_invoice),
        _lines(note.lines, "Total credited", Money(note.total_minor, note.currency)),
        p(
            {"class": "note"},
            f"This amount is taken off invoice {tax_invoice.number_text} and"
            " refunded to the way it was paid.",
        ),
    )


def invoice_document(tax_invoice: Invoice, for_pdf: bool) -> Html:
    return _document(
        f"Invoice {tax_invoice.number_text}", invoice_body(tax_invoice), for_pdf
    )


def credit_note_document(note: CreditNote, tax_invoice: Invoice, for_pdf: bool) -> Html:
    """`tax_invoice`: the one it takes from, whose parties are its own."""
    return _document(
        f"Credit note {note.number_text}", credit_note_body(note, tax_invoice), for_pdf
    )


def _document(name: str, content: Html, for_pdf: bool) -> Html:
    """The whole document. The page links the stylesheet; the PDF is given
    it by WeasyPrint, which may fetch nothing."""
    stylesheet: Child = None
    if not for_pdf:
        stylesheet = link({"rel": "stylesheet", "href": static_url("css/invoice.css")})
    page = html(
        {"lang": "en"},
        head(
            {},
            meta({"charset": "utf-8"}),
            meta(
                {"name": "viewport", "content": "width=device-width, initial-scale=1"}
            ),
            meta({"name": "robots", "content": "noindex"}),
            link(
                {
                    "rel": "icon",
                    "href": static_url("checkout.svg"),
                    "type": "image/svg+xml",
                }
            ),
            title({}, name),
            stylesheet,
        ),
        body({}, content),
    )
    return document(page)
