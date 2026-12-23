"""The invoice, drawn from its rows by one function: as a page
(`/o/{token}/invoice`) and, through WeasyPrint, as a PDF
(docs/design-payments.md §6). Never re-derived from the quote.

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

from mor.invoices.records import Invoice, InvoiceLine, InvoiceSection
from mor.money.amount import Money
from mor.web.staff_layout import STATIC_DIR, money_text, static_url


INVOICE_CSS = STATIC_DIR / "css" / "invoice.css"

SECTION_HEADINGS: Final = MappingProxyType[InvoiceSection, str | None](
    {
        InvoiceSection.GOODS: None,
        InvoiceSection.SHIPPING: None,
        InvoiceSection.TAX: "Tax",
        InvoiceSection.BORDER: "Duties and taxes paid at the border on your behalf",
    }
)


def _row(tax_invoice: Invoice, line: InvoiceLine) -> Html:
    description: list[Child] = [line.description]
    if line.rule_text is not None:
        description.append(span({"class": "rule"}, line.rule_text))
    return tr(
        {},
        td({}, description),
        td({"class": "num"}, "" if line.quantity is None else str(line.quantity)),
        td(
            {"class": "num"}, money_text(Money(line.amount_minor, tax_invoice.currency))
        ),
    )


def _address(lines: list[str | None]) -> Html:
    shown: list[Child] = []
    for text in lines:
        if text:
            shown.append(span({}, text))
    return address({}, shown)


def invoice_body(tax_invoice: Invoice) -> Html:
    rows: list[Child] = []
    for part in InvoiceSection:
        heading = SECTION_HEADINGS[part]
        in_section: list[Child] = []
        for line in tax_invoice.lines:
            if line.section == part:
                in_section.append(_row(tax_invoice, line))
        if not in_section:
            continue
        if heading is not None:
            rows.append(tr({"class": "section"}, th({"colspan": "3"}, heading)))
        rows.extend(in_section)
    registration: Child = None
    if tax_invoice.seller_tax_label is not None:
        registration = p(
            {}, f"{tax_invoice.seller_tax_label}: {tax_invoice.seller_tax_id}"
        )
    buyer = tax_invoice.buyer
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
        section(
            {"class": "parties"},
            div(
                {},
                h2({}, "Seller"),
                _address([tax_invoice.seller_name, tax_invoice.seller_address]),
                registration,
                # "Co., Ltd." ends the sentence itself.
                p(
                    {},
                    f"Sold on behalf of {tax_invoice.merchant_legal_name.rstrip('.')}.",
                ),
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
        ),
        table(
            {"class": "lines"},
            thead(
                {},
                tr(
                    {},
                    th({}, "Description"),
                    th({"class": "num"}, "Qty"),
                    th({"class": "num"}, f"Amount ({tax_invoice.currency.value})"),
                ),
            ),
            tbody({}, rows),
            tfoot(
                {},
                tr(
                    {"class": "total"},
                    th({"colspan": "2"}, "Total paid"),
                    td(
                        {"class": "num"},
                        money_text(
                            Money(tax_invoice.total_minor, tax_invoice.currency)
                        ),
                    ),
                ),
            ),
        ),
        p(
            {"class": "note"},
            "Item prices include our fees. Nothing more is due on delivery.",
        ),
    )


def invoice_document(tax_invoice: Invoice, for_pdf: bool) -> Html:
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
            title({}, f"Invoice {tax_invoice.number_text}"),
            stylesheet,
        ),
        body({}, invoice_body(tax_invoice)),
    )
    return document(page)
