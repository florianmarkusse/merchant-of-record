"""The staff Merchants pages (docs/design-storefront.md §6): who sells with us, and one
merchant with the form that approves it under the names and address staff give.

    GET  /staff/merchants                 every merchant
    GET  /staff/merchants/{merchant_id}   one
    POST /staff/merchants/{merchant_id}   its names and address; "decide" says whether
                                          it is approved with them
    POST …/{merchant_id}/copy             {"copy", "how"}: ask its shop again for the
                                          copy of an order that was left open
    POST …/{merchant_id}/people           {"email"}: may sign in as it
    POST …/{merchant_id}/people/end       {"person"}: may not any more

The form carries what its page showed, and is refused if that changed since. Suspending
a merchant is `python -m mor.merchants kyb`. Mounted outside prod only until staff
sign-in exists, as the other staff pages.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

import msgspec
from conventions_core.dates import nato_minute
from email_kit.address import parse_address
from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    form,
    h1,
    h2,
    hidden,
    input_,
    label,
    p,
    span,
    strong,
    td,
    tr,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from mor.audit import Actor, ActorKind
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.hosts.records import HostState, HostUse, MerchantHost
from mor.hosts.serving import storefront_address
from mor.hosts.store import hosts_of
from mor.ids import (
    ActorId,
    MerchantId,
    OrderCopyId,
    PersonId,
    ShopConnectionId,
    ShopDomain,
    StorefrontSlug,
)
from mor.merchants.records import KybState, Merchant
from mor.merchants.store import find_merchant, merchants
from mor.order_copies.flow import (
    AskedAgain,
    NothingToAsk,
    Retry,
    ask_again,
    ways_to_ask,
)
from mor.order_copies.records import OrderCopy, OrderCopyState
from mor.order_copies.store import copies_left_open
from mor.orders.review import ConfirmationCounts, confirmation_counts
from mor.people.access import (
    AccessEnded,
    AccessGiven,
    HasAccess,
    HasNoAccess,
    end_access,
    give_access,
    people_of,
)
from mor.people.records import PersonWithAccess
from mor.public_ids import merchant_public_id, order_public_id, parse_merchant_id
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
from mor.web.forms import posted_form, read_form, same_origin
from mor.web.staff_layout import back_to, grid, staff_page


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


class PersonForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    email: Annotated[str, Meta(max_length=300)]


class CopyForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    copy: OrderCopyId
    how: Retry


class PersonEndForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    person: PersonId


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
    people: tuple[PersonWithAccess, ...]
    left_open: tuple[OrderCopy, ...]
    hosts: tuple[MerchantHost, ...]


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


def _host_text(host: MerchantHost) -> str:
    match host.used_for:
        case HostUse.STOREFRONT:
            use = "for its storefront"
        case HostUse.CHECKOUT:
            use = "for its checkout"
    match host.state:
        case HostState.ASKED:
            return f"{use}, waits for its DNS record"
        case HostState.POINTING:
            return f"{use}, leads to us and does not open yet"
        case HostState.SERVING:
            return f"{use}, is in use"
        case HostState.ENDED:
            return f"{use}, is gone"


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
                address = await storefront_address(conn, settings, storefront)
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
    listing: Child = p({"class": "muted"}, "There are no merchants yet.")
    if rows:
        listing = grid(
            ("Merchant", "Legal name", "Approval", "Address", "Storefront"), rows
        )
    return HTMLResponse(
        staff_page("Merchants", PAGE, h1({}, "Merchants"), listing).markup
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
    return hidden(name, value)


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
    for host in seen.hosts:
        said.append(p({}, f"Its own address, {host.host}, {_host_text(host)}."))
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
            f"{counts.waiting} waiting, {counts.confirmed} confirmed, {counts.taken}"
            f" confirmed as its shop took the goods, {counts.out_of_stock} out of"
            f" stock, {counts.timed_out} not answered in time.",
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


def _way_words(copy: OrderCopy, way: Retry) -> str:
    match way:
        case "look":
            return "Ask its shop again"
        case "make":
            if copy.state == OrderCopyState.FAILED:
                return "Try again"
            return "Its shop has none: make it"


def _left_open(seen: MerchantSeen) -> list[Child]:
    """The copies of its orders that wait for a person: the merchant has the same
    buttons."""
    domains: dict[ShopConnectionId, ShopDomain] = {}
    for shop in seen.shops:
        domains[shop.connection_id] = shop.shop_domain
    rows: list[Child] = []
    for copy in seen.left_open:
        number = order_public_id(copy.order_id)
        ways: list[Child] = []
        for way in ways_to_ask(copy):
            words = _way_words(copy, way)
            ways.append(
                form(
                    {
                        "method": "post",
                        "action": f"{merchant_address(seen.seller.id)}/copy",
                    },
                    hidden("copy", str(copy.id)),
                    hidden("how", way),
                    button(
                        {"type": "submit", "aria-label": f"{words}, order {number}"},
                        words,
                    ),
                )
            )
        named = "none we know of" if copy.shop_order_id is None else copy.shop_order_id
        rows.append(
            tr(
                {},
                td({}, number),
                td({}, domains[copy.connection_id]),
                td({}, named),
                td({}, copy.detail or ""),
                td({}, div({"class": "actions"}, ways)),
            )
        )
    if not rows:
        return []
    return [
        h2({}, "Orders its shop may lack"),
        p(
            {},
            "We could not settle whether its shop has these, or it refused them. The"
            " orders themselves go on.",
        ),
        grid(("Order", "Shop", "Its order there", "Why", ""), rows),
    ]


def _people(seen: MerchantSeen) -> list[Child]:
    address = f"{merchant_address(seen.seller.id)}/people"
    listing: Child = p(
        {"class": "muted"}, "Nobody yet, but whoever opens our app in its shop."
    )
    rows: list[Child] = []
    for person in seen.people:
        rows.append(
            tr(
                {},
                td({}, person.email),
                td({}, nato_minute(person.since)),
                td(
                    {},
                    form(
                        {"method": "post", "action": f"{address}/end"},
                        hidden("person", str(person.id)),
                        button(
                            {
                                "type": "submit",
                                "aria-label": f"End access of {person.email}",
                            },
                            "End access",
                        ),
                    ),
                ),
            )
        )
    if rows:
        listing = grid(("Email", "Since", ""), rows)
    return [
        h2({}, "Who signs in as it"),
        listing,
        form(
            {"class": "order", "method": "post", "action": address},
            div(
                {"class": "fields"},
                label(
                    {"class": "field"},
                    span({"class": "label"}, "Email"),
                    input_(
                        {
                            "type": "email",
                            "name": "email",
                            "autocomplete": "off",
                            "required": True,
                        }
                    ),
                    span(
                        {"class": "hint"},
                        "We send nothing: tell them to sign in at /sign-in.",
                    ),
                ),
            ),
            p({}, button({"type": "submit"}, "Give access")),
        ),
    ]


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
        p({}, a({"href": PAGE}, "All merchants")),
        h1({}, seen.seller.display_name),
        p({"role": "status"}, strong({}, note)) if note else None,
        p({"class": "notice bad", "role": "alert"}, refused) if refused else None,
        _about(seen, settings),
        _confirming(seen.counts),
        _left_open(seen),
        h2({}, "Names and approval"),
        _merchant_form(seen, typed),
        _people(seen),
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
        people=tuple(await people_of(conn, merchant_id)),
        left_open=tuple(await copies_left_open(conn, merchant_id)),
        hosts=tuple(await hosts_of(conn, merchant_id)),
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
            return back_to(merchant_address(merchant_id), note)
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


async def post_copy(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    merchant_id = parse_merchant_id(request.path_params["merchant_id"])
    if merchant_id is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    sent = await posted_form(request, CopyForm)
    if isinstance(sent, Response):
        return sent
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        ended = await ask_again(conn, sent.copy, sent.how, PERSON, now, rng)
    match ended:
        case AskedAgain():
            note = "its shop is asked again"
        case NothingToAsk() | None:
            note = "nothing to ask: that is settled already"
    return back_to(merchant_address(merchant_id), note)


async def post_person(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    merchant_id = parse_merchant_id(request.path_params["merchant_id"])
    if merchant_id is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    sent = await posted_form(request, PersonForm)
    if isinstance(sent, Response):
        return sent
    email = parse_address(sent.email)
    if email is None:
        return await _refused(
            settings,
            open_connection,
            merchant_id,
            None,
            "Not given: that is not one email address.",
        )
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await find_merchant(conn, merchant_id) is None:
            return Response(NO_SUCH_MERCHANT, status_code=404)
        given = await give_access(conn, merchant_id, email, PERSON, now, rng)
    match given:
        case AccessGiven():
            note = "access given"
        case HasAccess():
            note = "that person has access already"
    return back_to(merchant_address(merchant_id), note)


async def post_person_end(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    merchant_id = parse_merchant_id(request.path_params["merchant_id"])
    if merchant_id is None:
        return Response(NO_SUCH_MERCHANT, status_code=404)
    sent = await posted_form(request, PersonEndForm)
    if isinstance(sent, Response):
        return sent
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await find_merchant(conn, merchant_id) is None:
            return Response(NO_SUCH_MERCHANT, status_code=404)
        ended = await end_access(conn, merchant_id, sent.person, PERSON, now)
    match ended:
        case AccessEnded():
            note = "access ended"
        case HasNoAccess():
            note = "that person has no access any more"
    return back_to(merchant_address(merchant_id), note)
