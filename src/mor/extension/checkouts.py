"""A checkout for a buyer who comes from the merchant's own shop
(docs/design-in-shop.md §2): made by the same function as a cart's of our storefront
(`mor.storefront.selling.sell`), from what the shop's extension named. The state of the
storefront we host says nothing here. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from postgresql_kit.rows import fetch_all, has_row, one_row

from mor.checkout.countries import sold_into
from mor.checkout.details import Details, store_details
from mor.checkout.flow import shown_as_over
from mor.checkout.records import CheckoutSession, SessionState
from mor.checkout.sessions import find_session
from mor.config import Environment
from mor.db.connect import Connection
from mor.extension.keys import SellingShop
from mor.ids import (
    CheckoutSessionId,
    CountryCode,
    ExtensionRequestId,
    ShopVariantId,
    VariantId,
    new_uuid7,
)
from mor.markets.store import market_in_force
from mor.merchants.store import read_merchant, share_merchant
from mor.storefront.records import MOST_LINES, MOST_OF_ONE, CartItem
from mor.storefront.selling import (
    EmptyCart,
    Gone,
    LinesRefused,
    NotSellable,
    NotSelling,
    NotSoldThere,
    TooFew,
    TooHeavy,
    Wanted,
    sell,
)
from mor.storefront.settings import selling_blocker


@dataclass(frozen=True)
class ShopLine:
    platform_variant_id: ShopVariantId
    quantity: int


@dataclass(frozen=True, kw_only=True)
class ShopRequest:
    """`id`: the extension's own, new for each press of the buyer's button. `sha256`: of
    what it asked, so that another request under the same id is told apart."""

    id: ExtensionRequestId
    sha256: bytes
    lines: tuple[ShopLine, ...]
    country: CountryCode
    cart_url: str
    frame_origin: str  # of the cart's page
    thank_you_url: str | None  # None: a buyer who paid lands on our page
    details: Details | None  # what the buyer had typed in the shop's form


@dataclass(frozen=True)
class Checkout:
    """Made now, or before for the same request."""

    session_id: CheckoutSessionId


@dataclass(frozen=True)
class RequestReused:
    """The id was used for another request, a fault of the extension, or for a checkout
    whose details are erased, so that we cannot tell."""


@dataclass(frozen=True)
class TooMany:
    """More lines, or more of one variant, than we sell at once."""


@dataclass(frozen=True)
class ShopLineRefused:
    """`left` None: we do not sell it."""

    platform_variant_id: ShopVariantId
    left: int | None


@dataclass(frozen=True)
class ShopLinesRefused:
    lines: tuple[ShopLineRefused, ...]


type InShopRefusal = NotSelling | NotSoldThere | TooHeavy | TooMany | ShopLinesRefused


@dataclass(frozen=True)
class _ClaimRow:
    request_sha256: bytes | None  # None: erased with the buyer's details
    session_id: CheckoutSessionId | None


async def _claim(
    conn: Connection, shop: SellingShop, request: ShopRequest, now: datetime
) -> Checkout | RequestReused | None:
    """None: the request is new, and its row is ours to fill in. One sent twice at once
    waits here for the other."""
    claimed = await has_row(
        conn,
        """
        INSERT INTO shop_checkout
          (connection_id, request_id, request_sha256, created_at)
        VALUES (%(shop)s, %(request)s, %(sha256)s, %(now)s)
        ON CONFLICT (connection_id, request_id) DO NOTHING
        RETURNING request_id
        """,
        {
            "shop": shop.id,
            "request": request.id,
            "sha256": request.sha256,
            "now": now,
        },
    )
    if claimed:
        return None
    before = await one_row(
        conn,
        """
        SELECT request_sha256, session_id FROM shop_checkout
        WHERE connection_id = %(shop)s AND request_id = %(request)s
        """,
        {"shop": shop.id, "request": request.id},
        _ClaimRow,
    )
    if before.request_sha256 != request.sha256:
        return RequestReused()
    assert before.session_id is not None, "filled in before its row was committed"
    return Checkout(before.session_id)


@dataclass(frozen=True)
class _VariantRow:
    id: VariantId
    platform_variant_id: ShopVariantId


async def _variants(
    conn: Connection, shop: SellingShop, named: list[ShopVariantId]
) -> dict[ShopVariantId, VariantId]:
    rows = await fetch_all(
        conn,
        """
        SELECT id, platform_variant_id FROM variant
        WHERE connection_id = %(shop)s AND platform_variant_id = ANY(%(named)s)
        ORDER BY id
        """,
        {"shop": shop.id, "named": named},
        _VariantRow,
    )
    found: dict[ShopVariantId, VariantId] = {}
    for row in rows:
        found[row.platform_variant_id] = row.id
    return found


def _added_up(lines: tuple[ShopLine, ...]) -> dict[ShopVariantId, int]:
    """A shop's cart may hold a variant on several lines."""
    wanted: dict[ShopVariantId, int] = {}
    for line in lines:
        before = wanted.get(line.platform_variant_id, 0)
        wanted[line.platform_variant_id] = before + line.quantity
    return wanted


async def start_in_shop(
    conn: Connection,
    shop: SellingShop,
    request: ShopRequest,
    environment: Environment,
    now: datetime,
    rng: random.Random,
) -> Checkout | RequestReused | InShopRefusal:
    """After a refusal the caller rolls back, which leaves the request's id free."""
    before = await _claim(conn, shop, request, now)
    if before is not None:
        return before
    wanted = _added_up(request.lines)
    if len(wanted) > MOST_LINES or max(wanted.values()) > MOST_OF_ONE:
        return TooMany()
    await share_merchant(conn, shop.merchant_id)
    seller = await read_merchant(conn, shop.merchant_id)
    if selling_blocker(seller, environment) is not None:
        return NotSelling()
    ours = await _variants(conn, shop, list(wanted))
    items: list[CartItem] = []
    theirs: dict[VariantId, ShopVariantId] = {}
    for platform_variant_id, quantity in wanted.items():
        variant_id = ours.get(platform_variant_id)
        if variant_id is None:
            # An id of nothing: it is refused beside the others, as one that is gone.
            variant_id = VariantId(new_uuid7(now, rng))
        theirs[variant_id] = platform_variant_id
        items.append(CartItem(variant_id, quantity))
    sold = await sell(
        conn,
        seller,
        Wanted(
            items=tuple(items),
            country=request.country,
            cart_url=request.cart_url,
            storefront_id=None,
            connection_id=shop.id,
            thank_you_url=request.thank_you_url,
            framed_by=request.frame_origin,
        ),
        now,
        rng,
    )
    match sold:
        case CheckoutSession(id=session_id):
            if request.details is not None:
                await store_details(conn, session_id, request.details, now)
            await conn.execute(
                """
                UPDATE shop_checkout SET session_id = %(session)s
                WHERE connection_id = %(shop)s AND request_id = %(request)s
                """,
                {"session": session_id, "shop": shop.id, "request": request.id},
            )
            return Checkout(session_id)
        case NotSelling() | NotSoldThere() | TooHeavy():
            return sold
        case LinesRefused(lines=lines):
            return _as_the_shop_names_them(lines, theirs)
        case EmptyCart():
            raise AssertionError("a request has a line")


def _as_the_shop_names_them(
    lines: tuple[Gone | NotSellable | TooFew, ...],
    theirs: dict[VariantId, ShopVariantId],
) -> ShopLinesRefused:
    refused: list[ShopLineRefused] = []
    for line in lines:
        match line:
            case Gone(variant_id=variant_id) | NotSellable(variant_id=variant_id):
                refused.append(ShopLineRefused(theirs[variant_id], None))
            case TooFew(variant_id=variant_id, left=left):
                refused.append(ShopLineRefused(theirs[variant_id], left))
    return ShopLinesRefused(tuple(refused))


async def countries_covered(
    conn: Connection, shop: SellingShop, environment: Environment, now: datetime
) -> tuple[CountryCode, ...]:
    """Where we sell at all, for the shop to know when our checkout takes the place of
    its own; none while it may not sell. Whether a cart may go there is answered as its
    checkout starts."""
    seller = await read_merchant(conn, shop.merchant_id)
    if selling_blocker(seller, environment) is not None:
        return ()
    market = await market_in_force(conn)
    return () if market is None else sold_into(market, now.date())


type CheckoutStanding = Literal["open", "paying", "paid", "over"]


async def checkout_standing(
    conn: Connection,
    shop: SellingShop,
    session_id: CheckoutSessionId,
    now: datetime,
) -> CheckoutStanding | None:
    """For the shop to empty the cart of a buyer who paid, and to lead one who comes
    again to the checkout it has. None: not the shop's."""
    session = await find_session(conn, session_id)
    if session is None or session.connection_id != shop.id:
        return None
    if session.state == SessionState.COMPLETED:
        return "paid"
    if session.state == SessionState.PAYING:
        return "paying"
    return "over" if shown_as_over(session, now) else "open"
