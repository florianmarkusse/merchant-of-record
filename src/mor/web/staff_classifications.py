"""The staff Classifications page (docs/design-shipments.md §4): our HS code
per merchant SKU, set before the SKU is sold. A form sets a SKU's code,
new or changed; the codes in force are listed per merchant. A change
never touches lines already sold.

    GET  /staff/classifications     the form and the codes in force
    POST /staff/classifications     {"merchant", "sku", "hs_code"}

Mounted outside prod only until staff sign-in exists, as the other staff
pages; until then the actor is this page, not a person.
"""

import random
from dataclasses import dataclass
from datetime import datetime

import msgspec
from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    button,
    form,
    h1,
    h2,
    input_,
    label,
    option,
    p,
    section,
    select,
    strong,
    td,
    tr,
)
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.ids import ActorId, MerchantSku
from mor.merchants.classifications import (
    SkuClassification,
    classifications_in_force,
    classify,
    parse_our_code,
)
from mor.merchants.records import Merchant
from mor.merchants.store import find_merchant, merchants
from mor.public_ids import merchant_public_id, parse_merchant_id
from mor.web.forms import posted_form
from mor.web.staff_layout import back_to, grid, staff_page


PAGE = "/staff/classifications"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-classifications-page"))
MAX_SKU = 200


class ClassifyForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    merchant: str
    sku: str
    hs_code: str


@dataclass(frozen=True)
class SellerCodes:
    """A merchant and its codes in force."""

    seller: Merchant
    classifications: dict[MerchantSku, SkuClassification]


async def page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    async with await connect(database_url, open_connection=open_connection) as conn:
        sellers = await merchants(conn)
        in_force: list[SellerCodes] = []
        for seller in sellers:
            codes = await classifications_in_force(conn, seller.id)
            in_force.append(SellerCodes(seller, codes))
    note = request.query_params.get("note")
    return HTMLResponse(render(in_force, note).markup)


async def set_code(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    sent = await posted_form(request, ClassifyForm)
    if isinstance(sent, Response):
        return sent
    merchant_id = parse_merchant_id(sent.merchant)
    if merchant_id is None:
        return Response("bad form", status_code=400)
    sku = sent.sku.strip()
    if not sku or len(sku) > MAX_SKU:
        return back_to(PAGE, "not classified: give the SKU as the merchant sends it")
    hs_code = parse_our_code(sent.hs_code)
    if hs_code is None:
        return back_to(PAGE, "not classified: an HS code is 6 to 10 digits")
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await find_merchant(conn, merchant_id) is None:
            return Response("no such merchant", status_code=404)
        await classify(conn, merchant_id, MerchantSku(sku), hs_code, PERSON, now, rng)
    return back_to(PAGE, f"{sku} is now {hs_code}")


def _form(sellers: list[Merchant]) -> Html:
    options: list[Child] = []
    for seller in sellers:
        options.append(
            option({"value": str(merchant_public_id(seller.id))}, seller.display_name)
        )
    return form(
        {"method": "post", "action": PAGE},
        label({}, "Merchant ", select({"name": "merchant"}, options)),
        " ",
        label(
            {},
            "SKU ",
            input_(
                {"type": "text", "name": "sku", "required": True, "maxlength": MAX_SKU}
            ),
        ),
        " ",
        label(
            {},
            "HS code ",
            input_(
                {
                    "type": "text",
                    "name": "hs_code",
                    "required": True,
                    "inputmode": "numeric",
                    "pattern": "[0-9. ]{6,14}",
                }
            ),
        ),
        " ",
        button({"type": "submit"}, "Classify"),
    )


def _table(classifications: dict[MerchantSku, SkuClassification]) -> Html:
    if not classifications:
        return p({"class": "muted"}, "No SKU classified yet.")
    rows: list[Child] = []
    for sku in sorted(classifications):
        classification = classifications[sku]
        rows.append(
            tr(
                {},
                td({}, sku),
                td({}, classification.hs_code),
                td({}, nato_minute(classification.created_at)),
                td({}, classification.actor_id),
            )
        )
    return grid(("SKU", "HS code", "Since", "By"), rows)


def render(in_force: list[SellerCodes], note: str | None) -> Html:
    sellers: list[Merchant] = []
    sections: list[Child] = []
    for codes in in_force:
        seller = codes.seller
        sellers.append(seller)
        sections.append(
            section(
                {},
                h2({}, f"{seller.display_name} ({merchant_public_id(seller.id)})"),
                _table(codes.classifications),
            )
        )
    return staff_page(
        "Classifications",
        PAGE,
        h1({}, "Classifications"),
        p({"role": "status"}, strong({}, note)) if note else None,
        p(
            {"class": "muted"},
            "Our HS code for each merchant SKU. A line is sold only under a"
            " SKU classified here; the merchant's own code is a hint. A new"
            " code applies to sessions from now on; lines already sold keep"
            " theirs.",
        ),
        _form(sellers) if sellers else p({"class": "muted"}, "No merchants yet."),
        sections,
    )
