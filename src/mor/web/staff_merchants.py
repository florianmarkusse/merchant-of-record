"""The staff Merchants pages (docs/design-storefront.md §6): who sells with us, and one
merchant with the form that approves it under the names and address staff give.

    GET  /staff/merchants                 every merchant
    GET  /staff/merchants/{merchant_id}   one
    POST /staff/merchants/{merchant_id}   its names and address; "decide" says whether
                                          it is approved with them

The form carries what its page showed, and is refused if that changed since. Suspending
a merchant is `python -m mor.merchants kyb`. Mounted outside prod only until staff
sign-in exists, as the other staff pages.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlencode

import msgspec
from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    form,
    h1,
    h2,
    input_,
    label,
    p,
    span,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.ids import ActorId, MerchantId, StorefrontSlug
from mor.merchants.records import KybState, Merchant
from mor.merchants.store import find_merchant, merchants
from mor.orders.review import ConfirmationCounts, confirmation_counts
from mor.public_ids import merchant_public_id, parse_merchant_id
from mor.shops.comparing import ComparedShop, compared_shops
from mor.storefront.addresses import storefront_origin
from mor.storefront.approving import (
    AddressTaken,
    ChangedSince,
    Names,
    Naming,
    NoSuchMerchant,
    Settled,
    settle_merchant,
)
from mor.storefront.records import Storefront, StorefrontState
from mor.storefront.slugs import MOST_LETTERS, parse_slug
from mor.storefront.store import storefront_of
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import staff_page


PAGE = "/staff/merchants"
PERSON = Actor(ActorKind.STAFF, ActorId("staff-merchants-page"))
NO_SUCH_MERCHANT = "no such merchant"
LONGEST_NAME = 200

# On one line, with something to read.
type Name = Annotated[
    str,
    Meta(
        pattern=r"^[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f][^\x00-\x1f\x7f]*$",
        max_length=LONGEST_NAME,
    ),
]
type Shown = Annotated[str, Meta(max_length=2000)]


class MerchantForm(
    msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True
):
    legal_name: Name
    display_name: Name
    decide: Literal["save", "approve"]
    seen_legal_name: Shown
    seen_display_name: Shown
    # Both left out for a merchant without a storefront.
    slug: Annotated[str, Meta(max_length=100)] | None = None
    seen_slug: StorefrontSlug | None = None


@dataclass(frozen=True, kw_only=True)
class MerchantSeen:
    seller: Merchant
    storefront: Storefront | None
    shops: tuple[ComparedShop, ...]
    counts: ConfirmationCounts


def merchant_address(merchant_id: MerchantId) -> str:
    return f"{PAGE}/{merchant_public_id(merchant_id)}"


def _kyb_text(state: KybState) -> str:
    match state:
        case KybState.PENDING:
            return "waits for our approval"
        case KybState.APPROVED:
            return "approved"
        case KybState.SUSPENDED:
            return "suspended"


def _state_text(state: StorefrontState) -> str:
    match state:
        case StorefrontState.PREVIEW:
            return "in preview"
        case StorefrontState.LIVE:
            return "live"
        case StorefrontState.PAUSED:
            return "paused"
        case StorefrontState.CLOSED:
            return "closed"


# --- the list ------------------------------------------------------------------------


async def page(settings: Settings, open_connection: Connect) -> Response:
    rows: list[Child] = []
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        for seller in await merchants(conn):
            storefront = await storefront_of(conn, seller.id)
            address = state = ""
            if storefront is not None:
                address = storefront_origin(settings, storefront.slug)
                state = _state_text(storefront.state)
            rows.append(
                tr(
                    {},
                    td(
                        {},
                        a({"href": merchant_address(seller.id)}, seller.display_name),
                    ),
                    td({}, seller.legal_name),
                    td({}, _kyb_text(seller.kyb_state)),
                    td({}, address),
                    td({}, state),
                )
            )
    heads: list[Child] = []
    for heading in ("Merchant", "Legal name", "Approval", "Address", "Storefront"):
        heads.append(th({}, heading))
    listing: Child = p({"class": "muted"}, "There are no merchants yet.")
    if rows:
        listing = div(
            {"class": "scroll"},
            table({"class": "grid"}, thead({}, tr({}, heads)), tbody({}, rows)),
        )
    return HTMLResponse(
        staff_page("Merchants", PAGE, (), h1({}, "Merchants"), listing).markup
    )


# --- one merchant --------------------------------------------------------------------


def _field(name: str, words: str, value: str, longest: int, hint: str) -> Html:
    return label(
        {"class": "field"},
        span({"class": "label"}, words),
        input_(
            {
                "type": "text",
                "name": name,
                "value": value,
                "maxlength": longest,
                "autocomplete": "off",
                "required": True,
            }
        ),
        span({"class": "hint"}, hint),
    )


def _hidden(name: str, value: str) -> Html:
    return input_({"type": "hidden", "name": name, "value": value})


def _names_of(seen: MerchantSeen) -> Names:
    slug = None if seen.storefront is None else seen.storefront.slug
    return Names(seen.seller.legal_name, seen.seller.display_name, slug)


@dataclass(frozen=True)
class _Typed:
    """What the fields hold; the address as it was typed."""

    legal_name: str
    display_name: str
    raw_slug: str


def _merchant_form(seen: MerchantSeen, typed: _Typed) -> Html:
    names = _names_of(seen)
    address: list[Child] = []
    if names.slug is not None:
        address.append(
            _field(
                "slug",
                "Storefront address",
                typed.raw_slug,
                MOST_LETTERS,
                "Small letters, digits and single hyphens. Once live, the address"
                " before leads to the new one.",
            )
        )
        address.append(_hidden("seen_slug", str(names.slug)))
    approve: Child = None
    if seen.seller.kyb_state != KybState.APPROVED:
        approve = button(
            {"type": "submit", "name": "decide", "value": "approve"},
            "Save and approve",
        )
    return form(
        {
            "class": "order",
            "method": "post",
            "action": merchant_address(seen.seller.id),
        },
        _hidden("seen_legal_name", names.legal_name),
        _hidden("seen_display_name", names.display_name),
        div(
            {"class": "fields"},
            _field(
                "legal_name",
                "Legal name",
                typed.legal_name,
                LONGEST_NAME,
                "As registered: invoices name it.",
            ),
            _field(
                "display_name",
                "Name buyers see",
                typed.display_name,
                LONGEST_NAME,
                "The merchant changes it itself until it is approved.",
            ),
            address,
        ),
        # The first is what Enter presses.
        p(
            {},
            button({"type": "submit", "name": "decide", "value": "save"}, "Save"),
            " ",
            approve,
        ),
    )


def _about(seen: MerchantSeen, settings: Settings) -> list[Child]:
    said: list[Child] = [
        p(
            {},
            f"{merchant_public_id(seen.seller.id)}: "
            f"{_kyb_text(seen.seller.kyb_state)}.",
        )
    ]
    domains: list[str] = []
    for shop in seen.shops:
        domains.append(str(shop.shop_domain))
    if domains:
        said.append(p({}, f"Its shops: {', '.join(domains)}."))
    storefront = seen.storefront
    if storefront is None:
        said.append(
            p(
                {"class": "muted"},
                "It has no storefront: no shop of its has installed our app.",
            )
        )
        return said
    origin = storefront_origin(settings, storefront.slug)
    link = origin
    match storefront.state:
        case StorefrontState.PREVIEW:
            link = f"{origin}/preview/{storefront.preview_token}/"
        case StorefrontState.LIVE | StorefrontState.PAUSED | StorefrontState.CLOSED:
            pass
    said.append(
        p(
            {},
            f"Its storefront is {_state_text(storefront.state)}: ",
            a({"href": link}, origin),
        )
    )
    return said


def _confirming(counts: ConfirmationCounts) -> list[Child]:
    """How well it answers for the orders that wait for it, to follow up."""
    said: list[Child] = [
        h2({}, "Orders it confirms"),
        p(
            {},
            f"{counts.waiting} waiting, {counts.confirmed} confirmed,"
            f" {counts.out_of_stock} out of stock, {counts.timed_out} not answered in"
            " time.",
        ),
    ]
    if counts.held_back > 0:
        said.append(
            p(
                {"class": "notice bad"},
                f"Not sold until it corrects its shop's stock: {counts.held_back} of"
                " its variants, which it said are out of stock. Ask it to.",
            )
        )
    return said


def _render(
    seen: MerchantSeen,
    settings: Settings,
    typed: _Typed,
    note: str | None,
    refused: str | None,
) -> Html:
    return staff_page(
        seen.seller.display_name,
        PAGE,
        (),
        p({}, a({"href": PAGE}, "All merchants")),
        h1({}, seen.seller.display_name),
        p({"role": "status"}, strong({}, note)) if note else None,
        p({"class": "notice bad", "role": "alert"}, refused) if refused else None,
        _about(seen, settings),
        _confirming(seen.counts),
        h2({}, "Names and approval"),
        _merchant_form(seen, typed),
    )


async def _seen(conn: Connection, merchant_id: MerchantId) -> MerchantSeen | None:
    seller = await find_merchant(conn, merchant_id)
    if seller is None:
        return None
    return MerchantSeen(
        seller=seller,
        storefront=await storefront_of(conn, merchant_id),
        shops=tuple(await compared_shops(conn, merchant_id)),
        counts=await confirmation_counts(conn, merchant_id),
    )


def _as_it_is(seen: MerchantSeen) -> _Typed:
    names = _names_of(seen)
    return _Typed(
        names.legal_name,
        names.display_name,
        "" if names.slug is None else str(names.slug),
    )


async def merchant_page(
    request: Request, settings: Settings, open_connection: Connect
) -> Response:
    merchant_id = parse_merchant_id(request.path_params["merchant_id"])
    if merchant_id is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        seen = await _seen(conn, merchant_id)
    if seen is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    note = request.query_params.get("note")
    return HTMLResponse(
        _render(seen, settings, _as_it_is(seen), note, None).markup,
        headers={"Cache-Control": "no-store"},
    )


async def _refused(
    settings: Settings,
    open_connection: Connect,
    merchant_id: MerchantId,
    typed: _Typed | None,
    why: str,
) -> Response:
    """The page again, with what was typed; None: with what is there now."""
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        seen = await _seen(conn, merchant_id)
    if seen is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    shown = _render(seen, settings, typed or _as_it_is(seen), None, why)
    return HTMLResponse(
        shown.markup, status_code=422, headers={"Cache-Control": "no-store"}
    )


def _wanted_slug(sent: MerchantForm) -> StorefrontSlug | None:
    """None: no address we give. The one it has may stay, even one kept for us."""
    if sent.slug is None:
        return None
    if sent.slug == sent.seen_slug:
        return sent.seen_slug
    return parse_slug(sent.slug)


async def post_merchant(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    merchant_id = parse_merchant_id(request.path_params["merchant_id"])
    if merchant_id is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    sent = await read_form(request, MerchantForm)
    if sent is None:
        return await _refused(
            settings,
            open_connection,
            merchant_id,
            None,
            "Not saved: each name needs something to read, on one line.",
        )
    typed = _Typed(sent.legal_name, sent.display_name, sent.slug or "")
    slug = _wanted_slug(sent)
    if slug is None and sent.seen_slug is not None:
        return await _refused(
            settings,
            open_connection,
            merchant_id,
            typed,
            "Not saved: that address is kept for ourselves, or is not made of small"
            " letters, digits and single hyphens.",
        )
    naming = Naming(
        seen=Names(sent.seen_legal_name, sent.seen_display_name, sent.seen_slug),
        wanted=Names(sent.legal_name.strip(), sent.display_name.strip(), slug),
    )
    state: KybState | None
    match sent.decide:
        case "save":
            state, note = None, "saved"
        case "approve":
            state, note = KybState.APPROVED, "approved"
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        settled = await settle_merchant(
            conn, merchant_id, state, naming, PERSON, now, rng
        )
    match settled:
        case Settled():
            query = urlencode({"note": note})
            return RedirectResponse(
                f"{merchant_address(merchant_id)}?{query}", status_code=303
            )
        case NoSuchMerchant():
            return Response(NO_SUCH_MERCHANT, status_code=404)
        case ChangedSince():
            return await _refused(
                settings,
                open_connection,
                merchant_id,
                None,
                "Not saved: its names or address changed since you opened the page."
                " This is how they are now.",
            )
        case AddressTaken():
            return await _refused(
                settings,
                open_connection,
                merchant_id,
                typed,
                "Not saved: another storefront has that address, or had it once live.",
            )
