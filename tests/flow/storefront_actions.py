"""A merchant's storefront and its buyers, for the serial and the concurrent runs of the
sync (docs/design-storefront.md §6, §10): it goes live or pauses, a buyer fills a cart,
starts a checkout from it and pays, now or some steps later, whatever its shop does.
Staff give it another address, on a page they opened now or before.

What a checkout or a payment was decided on is looked up again in the same transaction,
by statements of its own: under the locks it still has to be so."""

import hashlib
import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import (
    all_values,
    fetch_all,
    has_row,
    one_value,
)

from mor.catalog.entering import ShopLeft, lock_entry
from mor.catalog.needs import needs_of
from mor.catalog.quantities import (
    QuantitySet,
    set_storefront_quantity,
    shown_quantity,
)
from mor.catalog.seller_catalog import (
    categories_of,
    chosen_category,
    read_seller_catalog,
)
from mor.checkout import addresses
from mor.checkout.addresses import parse_address
from mor.checkout.flow import submit_address
from mor.checkout.records import CheckoutSession
from mor.checkout.sessions import session_by_id
from mor.db.connect import Connection
from mor.extension.checkouts import (
    Checkout,
    RequestReused,
    ShopLine,
    ShopLinesRefused,
    ShopRequest,
    TooMany,
    start_in_shop,
)
from mor.extension.keys import NewKey, key_standing, make_key, share_selling_shop
from mor.ids import (
    CartId,
    CheckoutSessionId,
    CountryCode,
    ExtensionRequestId,
    MerchantId,
    ProductId,
    ShopConnectionId,
    ShopVariantId,
    StockPoolId,
    StorefrontId,
    StorefrontSlug,
    VariantId,
    new_uuid7,
)
from mor.markets.store import load_market, market_in_force
from mor.merchants.records import KybState
from mor.merchants.ship_from import set_ship_from
from mor.merchants.store import read_merchant, set_kyb_state
from mor.messaging.guard import DuplicateGuard
from mor.payments.flow import AlreadyPaying, NotPayable, Paying, pay
from mor.provider_accounts import ProviderAccountKind
from mor.psp.accounts import add_route, create_psp_account
from mor.psp.port import (
    CaptureMode,
    PaymentMethod,
    PspProvider,
    SettlementMode,
    StatusMode,
)
from mor.shops.records import ConnectionState
from mor.shops.store import lock_connection
from mor.storefront.approving import (
    AddressTaken,
    ChangedSince,
    Names,
    Naming,
    NoSuchMerchant,
    Settled,
    settle_merchant,
)
from mor.storefront.carts import lock_cart, open_cart, set_quantity
from mor.storefront.records import StorefrontState
from mor.storefront.selling import (
    BUYER,
    EmptyCart,
    LinesRefused,
    NotSelling,
    NotSoldThere,
    TooHeavy,
    start_checkout,
)
from mor.storefront.settings import Moved, NotMoved, go_live, pause
from mor.storefront.store import storefront_of
from tests.flow.catalog_actions import STAFF
from tests.flow.entering_actions import MERCHANT
from tests.flow.taking_checks import left_now, taken_of_pool
from tests.helpers import ENV, KEYS, VENDOR_TIMEOUT
from tests.quote.fixtures import WAREHOUSE, quote_market


SG = CountryCode("SG")
CART_URL = "https://linen.shop.example/en/sg/cart"
BUYERS_ADDRESS = {
    addresses.NAME: "Tan Mei Ling",
    addresses.EMAIL: "mei@example.test",
    addresses.PHONE: "9123 4567",
    addresses.LINE1: "1 Example Road",
    addresses.CITY: "Singapore",
    addresses.POSTCODE: "123456",
    addresses.COUNTRY: "SG",
}

# Where a buyer's cart is: in the storefront we host, or in the merchant's own shop.
type Way = Literal["our storefront", "its own shop"]


def a_way(picks: random.Random) -> Way:
    return "its own shop" if picks.random() < 0.4 else "our storefront"


type Move = Literal["go live", "pause"]
MOVES: tuple[Move, ...] = ("go live", "go live", "go live", "pause")
# Few, so that two merchants want the same one, and one goes back to its own.
ADDRESSES = (
    StorefrontSlug("linen"),
    StorefrontSlug("silk"),
    StorefrontSlug("linen-co-2"),
)
STOREFRONT_MILESTONES = (
    "an address changed",
    "an address it was live at changed",
    "a storefront went live",
    "a storefront paused",
    "a storefront closed",
    "a closed storefront opened again",
    "a checkout started from a cart",
    "a checkout started in a shop",
    "no checkout: its shop left",
    "no checkout: not selling",
    "no checkout: a line cannot be sold",
    "a checkout can be paid",
    "no payment: the storefront closed",
    "no payment: its shop left",
    "no payment: sold out",
    "a payment took of a number",
    "a payment took of the shop's stock",
    "two variants sold from one pool",
    "a payment left open ended",
)


async def open_for_business(
    conn: Connection,
    control: httpx2.AsyncClient,
    merchant_ids: Sequence[MerchantId],
    now: datetime,
    rng: random.Random,
) -> None:
    """All a sale needs beside the products: market data, a PSP to pay at, and merchants
    we approved that say where they send from."""
    async with transaction(conn):
        await load_market(conn, quote_market(), "test", STAFF, now, rng)
        account = await create_psp_account(
            conn,
            "acct",
            PspProvider.FAKE,
            ProviderAccountKind.FAKE,
            "http://mor/_fake/psp/acct",
            VENDOR_TIMEOUT,
            StatusMode.PUSH_FAT,
            CaptureMode.SALE,
            DuplicateGuard.VENDOR_CONSTRAINT,
            (PaymentMethod.CARD,),
            "whsec-test",
            SettlementMode.FILE,
            now,
            rng,
            partial_refunds=True,
        )
        await add_route(conn, account.id, None, None, now, STAFF, now, rng)
        for merchant_id in merchant_ids:
            await set_ship_from(conn, merchant_id, WAREHOUSE, STAFF, now, rng)
            await set_kyb_state(conn, merchant_id, KybState.APPROVED, STAFF, now, rng)
    response = await control.post(
        "http://mor/_fake/psp/acct/setup",
        json={
            "capture": CaptureMode.SALE.value,
            "keyed": True,
            "webhook_url": f"http://mor/webhooks/psp/{account.id}",
            "webhook_secret": "whsec-test",
            "webhook_payload": "full",
            "refunds": "at_once",
            "partial_refunds": True,
        },
    )
    assert response.status_code == 204, response.text


async def move_storefront(
    conn: Connection, connection_id: ShopConnectionId, move: Move, now: datetime
) -> str:
    """The merchant's own step, from our app in its shop."""
    async with transaction(conn):
        entry = await lock_entry(conn, connection_id)
        if isinstance(entry, ShopLeft):
            return "refused: the shop left"
        moved: Moved | NotMoved
        match move:
            case "go live":
                moved = await go_live(conn, entry, ENV, MERCHANT, now)
                done = "a storefront went live"
            case "pause":
                moved = await pause(conn, entry, MERCHANT, now)
                done = "a storefront paused"
    match moved:
        case Moved():
            return done
        case NotMoved(reason=reason):
            # The entry's shop has our app, so its storefront is there and open.
            assert reason == "not_live" and move == "pause", (move, reason)
            return "not paused: it was not live"


async def open_address_form(
    conn: Connection, merchant_id: MerchantId, picks: random.Random
) -> Naming:
    """The staff page, with the address a person is about to type."""
    seller = await read_merchant(conn, merchant_id)
    storefront = await storefront_of(conn, merchant_id)
    assert storefront is not None
    slug = picks.choice(ADDRESSES)
    return Naming(
        seen=Names(seller.legal_name, seller.display_name, storefront.slug),
        wanted=Names(seller.legal_name, seller.display_name, slug),
    )


async def send_address_form(
    conn: Connection,
    merchant_id: MerchantId,
    naming: Naming,
    now: datetime,
    rng: random.Random,
) -> str:
    async with transaction(conn):
        settled = await settle_merchant(
            conn, merchant_id, KybState.APPROVED, naming, STAFF, now, rng
        )
        storefront = await storefront_of(conn, merchant_id)
    assert storefront is not None
    match settled:
        case Settled():
            assert storefront.slug == naming.wanted.slug, storefront
            if naming.seen.slug == naming.wanted.slug:
                return "the address it has"
            match storefront.state:
                case StorefrontState.LIVE | StorefrontState.PAUSED:
                    return "an address it was live at changed"
                case StorefrontState.PREVIEW | StorefrontState.CLOSED:
                    return "an address changed"
        case AddressTaken():
            assert storefront.slug == naming.seen.slug, storefront
            return "refused: the address is another's"
        case ChangedSince():
            assert storefront.slug != naming.seen.slug, storefront
            return "refused: the address changed since"
        case NoSuchMerchant():
            raise AssertionError("no merchant is ever removed")


@dataclass(frozen=True)
class _StorefrontRow:
    id: StorefrontId
    merchant_id: MerchantId


async def _variants(
    conn: Connection, merchant_id: MerchantId, *, sellable: bool
) -> list[VariantId]:
    """Of the merchant's products; `sellable`: only those that need nothing now."""
    seller = await read_merchant(conn, merchant_id)
    categories = categories_of(await market_in_force(conn))
    catalog = await read_seller_catalog(conn, seller, categories)
    found: list[VariantId] = []
    for product in catalog.products:
        for variant in product.variants:
            chosen = chosen_category(catalog, product)
            needs = needs_of(catalog.facts, product, variant, chosen)
            if not sellable or not needs:
                found.append(variant.id)
    return found


async def merchants_selling(conn: Connection) -> list[MerchantId]:
    """Those with a storefront, in any state."""
    storefronts = await fetch_all(
        conn, "SELECT id, merchant_id FROM storefront ORDER BY id", {}, _StorefrontRow
    )
    return [each.merchant_id for each in storefronts]


async def fill_a_cart(
    conn: Connection,
    merchant_id: MerchantId,
    picks: random.Random,
    now: datetime,
    rng: random.Random,
) -> CartId | None:
    """A buyer's new cart in the merchant's storefront, mostly of what is sold there.
    None: there is nothing to put in it."""
    shown = await _variants(conn, merchant_id, sellable=picks.random() < 0.8)
    if not shown:
        return None
    where = await storefront_of(conn, merchant_id)
    assert where is not None
    async with transaction(conn):
        cart = await open_cart(conn, where.id, now, rng)
    for variant_id in picks.sample(shown, picks.randint(1, min(2, len(shown)))):
        await put_in_the_cart(conn, cart.id, variant_id, picks.choice((1, 2, 2)), now)
    return cart.id


async def cart_of_one(
    conn: Connection,
    merchant_id: MerchantId,
    variant_id: VariantId,
    now: datetime,
    rng: random.Random,
) -> CartId:
    where = await storefront_of(conn, merchant_id)
    assert where is not None
    async with transaction(conn):
        cart = await open_cart(conn, where.id, now, rng)
    await put_in_the_cart(conn, cart.id, variant_id, 1, now)
    return cart.id


async def variants_of(conn: Connection, product_id: ProductId) -> list[VariantId]:
    """In the shop's order. None, as when its latest version was not read yet."""
    found = await all_values(
        conn,
        "SELECT id FROM variant WHERE product_id = %(product)s ORDER BY position, id",
        {"product": product_id},
        uuid.UUID,
    )
    return [VariantId(each) for each in found]


async def stock_for(conn: Connection, variant_id: VariantId, left: int) -> int:
    """What its shop has to count for so many to be left, beside what payments took of
    the pool it draws on."""
    pool = await one_value(
        conn,
        "SELECT stock_pool_id FROM variant WHERE id = %(variant)s",
        {"variant": variant_id},
        uuid.UUID,
    )
    taken = await taken_of_pool(conn, StockPoolId(pool))
    return taken + left


async def set_number(
    conn: Connection,
    connection_id: ShopConnectionId,
    variant_id: VariantId | None,
    quantity: int | None,
    now: datetime,
    rng: random.Random,
) -> None:
    """The merchant's own, on what it is shown at this moment."""
    async with transaction(conn):
        entry = await lock_entry(conn, connection_id)
        assert not isinstance(entry, ShopLeft)
        seen = await shown_quantity(conn, connection_id, variant_id)
        ended = await set_storefront_quantity(
            conn, entry, connection_id, variant_id, quantity, seen, MERCHANT, now, rng
        )
        assert ended == QuantitySet(), ended


async def put_in_the_cart(
    conn: Connection,
    cart_id: CartId,
    variant_id: VariantId,
    quantity: int,
    now: datetime,
) -> None:
    async with transaction(conn):
        cart = await lock_cart(conn, cart_id, now)
        if cart is not None:
            await set_quantity(conn, cart, variant_id, quantity, now)


async def _state_of(
    conn: Connection, session_or_cart: CartId | CheckoutSessionId
) -> StorefrontState:
    return await one_value(
        conn,
        """
        SELECT s.state FROM storefront s WHERE s.id = coalesce(
          (SELECT c.storefront_id FROM cart c WHERE c.id = %(id)s),
          (SELECT k.storefront_id FROM checkout_session k WHERE k.id = %(id)s)
        )
        """,
        {"id": session_or_cart},
        StorefrontState,
    )


async def _unsellable_lines(conn: Connection, session: CheckoutSession) -> int:
    """How many of its lines name what may not be sold now, or not so."""
    return await one_value(
        conn,
        """
        SELECT count(*) FROM checkout_session_line l
        WHERE l.session_id = %(session)s AND NOT EXISTS (
          SELECT 1 FROM variant v
          JOIN product p ON p.id = v.product_id
          JOIN shop_connection c ON c.id = p.connection_id
          LEFT JOIN catalog_defaults d ON d.merchant_id = p.merchant_id
          WHERE p.merchant_id = %(merchant)s AND v.merchant_sku = l.merchant_sku
            AND p.state = 'active' AND c.state <> 'uninstalled'
            AND v.id = l.variant_id
            AND l.maker_id = coalesce(p.maker_id, d.maker_id)
            AND l.currency = v.currency
            AND (l.unit_price_minor = v.price_minor OR c.prices_include_tax)
            AND (NOT c.prices_include_tax OR EXISTS (
              SELECT 1 FROM shop_price_answer a WHERE a.connection_id = c.id
                AND a.tax_setting_number = c.tax_setting_number
            ))
            AND l.classification_id = (
              SELECT k.id FROM sku_classification k
              WHERE k.merchant_id = p.merchant_id AND k.merchant_sku = l.merchant_sku
              ORDER BY k.number DESC LIMIT 1
            )
            AND NOT (EXISTS (
              SELECT 1 FROM variant o JOIN product q ON q.id = o.product_id
              WHERE q.merchant_id = p.merchant_id AND o.merchant_sku = v.merchant_sku
                AND q.id <> p.id AND q.state <> 'removed'
            ) AND EXISTS (
              SELECT 1 FROM variant o JOIN product q ON q.id = o.product_id
              WHERE q.merchant_id = p.merchant_id AND o.merchant_sku = v.merchant_sku
                AND o.stock_pool_id <> v.stock_pool_id
            ))
            AND NOT EXISTS (
              SELECT 1 FROM variant o
              WHERE o.product_id = p.id AND o.option_values = v.option_values
                AND o.id <> v.id
            )
        )
        """,
        {"session": session.id, "merchant": session.merchant_id},
        int,
    )


async def check_out(
    conn: Connection,
    cart_id: CartId,
    now: datetime,
    rng: random.Random,
    *,
    way: Way,
    alone: bool = True,
) -> str:
    """The buyer goes from its cart to checkout, and gives its address there. `alone`:
    no other buyer pays at this moment, as a checkout holds nothing back from one."""
    if way == "its own shop":
        return await _check_out_in_shop(conn, cart_id, now, rng, alone=alone)
    async with transaction(conn):
        cart = await lock_cart(conn, cart_id, now)
        if cart is None:
            return "no checkout: the cart is over"
        started = await start_checkout(conn, cart, SG, CART_URL, now, rng)
        state = await _state_of(conn, cart_id)
        match started:
            case NotSelling():
                assert state != StorefrontState.LIVE, cart
                return "no checkout: not selling"
            case EmptyCart():
                return "no checkout: an empty cart"
            case LinesRefused():
                return "no checkout: a line cannot be sold"
            case TooHeavy():
                return "no checkout: too heavy"
            case NotSoldThere():
                raise AssertionError("all that is sold may go to Singapore")
            case CheckoutSession():
                assert state == StorefrontState.LIVE, started
                assert await _unsellable_lines(conn, started) == 0, started
                if alone:
                    assert not await _too_few(conn, started.id), started
    await _give_address(conn, started.id, now, rng)
    return "a checkout started from a cart"


async def _give_address(
    conn: Connection, session_id: CheckoutSessionId, now: datetime, rng: random.Random
) -> None:
    address = parse_address(BUYERS_ADDRESS, frozenset({SG}))
    assert not isinstance(address, dict), address
    async with transaction(conn):
        await submit_address(conn, session_id, address, ENV, now, rng)


@dataclass(frozen=True)
class _ShopCartRow:
    connection_id: ShopConnectionId
    platform_variant_id: ShopVariantId
    quantity: int


async def _in_a_shops_cart(conn: Connection, cart_id: CartId) -> list[_ShopCartRow]:
    """What of the cart the shop of its first line has, as that shop names it."""
    rows = await fetch_all(
        conn,
        """
        SELECT v.connection_id, v.platform_variant_id, l.quantity
        FROM cart_line l JOIN variant v ON v.id = l.variant_id
        WHERE l.cart_id = %(cart)s AND v.connection_id IS NOT NULL
        ORDER BY l.position, l.cart_id, v.id
        """,
        {"cart": cart_id},
        _ShopCartRow,
    )
    return [row for row in rows if row.connection_id == rows[0].connection_id]


async def give_key(
    conn: Connection,
    connection_id: ShopConnectionId,
    now: datetime,
    rng: random.Random,
) -> bool:
    """Its merchant makes one where it has none. False: the shop left."""
    async with transaction(conn):
        connection = await lock_connection(conn, KEYS, connection_id)
        if connection.state == ConnectionState.UNINSTALLED:
            return False
        standing = await key_standing(conn, connection_id)
        if not standing.has_key:
            made = await make_key(
                conn, KEYS, connection, standing.number, MERCHANT, now, rng
            )
            assert isinstance(made, NewKey), made
    return True


async def _check_out_in_shop(
    conn: Connection,
    cart_id: CartId,
    now: datetime,
    rng: random.Random,
    *,
    alone: bool,
) -> str:
    """The same goods, in the cart of the shop itself: its extension asks for a
    checkout, and once more as if it got no answer. That we host a storefront
    too, and how it stands, says nothing."""
    held = await _in_a_shops_cart(conn, cart_id)
    if not held:
        return "no checkout: no shop has it"
    connection_id = held[0].connection_id
    if not await give_key(conn, connection_id, now, rng):
        return "no checkout: its shop left"
    request_id = new_uuid7(now, rng).hex
    request = ShopRequest(
        id=ExtensionRequestId(request_id),
        sha256=hashlib.sha256(request_id.encode()).digest(),
        lines=tuple(ShopLine(row.platform_variant_id, row.quantity) for row in held),
        country=SG,
        cart_url=CART_URL,
        frame_origin="https://linen.shop.example",
        thank_you_url=None,
        details=None,
    )
    async with transaction(conn) as tx:
        shop = await share_selling_shop(conn, KEYS, connection_id)
        if shop is None:
            return "no checkout: its shop left"
        started = await start_in_shop(conn, shop, request, ENV, now, rng)
        if not isinstance(started, Checkout):
            tx.force_rollback = True
        match started:
            case ShopLinesRefused():
                return "no checkout: a line cannot be sold"
            case TooHeavy():
                return "no checkout: too heavy"
            case NotSelling() | NotSoldThere() | TooMany() | RequestReused():
                raise AssertionError(started)
            case Checkout(session_id=session_id):
                session = await session_by_id(conn, session_id)
                assert await _unsellable_lines(conn, session) == 0, session
                if alone:
                    assert not await _too_few(conn, session_id), session
    async with transaction(conn):
        shop = await share_selling_shop(conn, KEYS, connection_id)
        if shop is not None:
            again = await start_in_shop(conn, shop, request, ENV, now, rng)
            assert again == started, "one request, and two checkouts"
    await _give_address(conn, session_id, now, rng)
    return "a checkout started in a shop"


async def quoted_sessions(conn: Connection) -> list[CheckoutSessionId]:
    found = await all_values(
        conn,
        "SELECT id FROM checkout_session WHERE state = 'quoted' ORDER BY id",
        {},
        uuid.UUID,
    )
    return [CheckoutSessionId(each) for each in found]


@dataclass(frozen=True, kw_only=True)
class _LineRow:
    variant_id: VariantId
    quantity: int
    there: bool
    from_pool: StockPoolId | None  # None: of a number of its merchant's, or not there


async def first_option(conn: Connection, session_id: CheckoutSessionId) -> str:
    return await one_value(
        conn,
        """
        SELECT o.key FROM quote_option o
        JOIN checkout_session s ON s.quote_id = o.quote_id
        WHERE s.id = %(session)s ORDER BY o.quote_id, o.option_no LIMIT 1
        """,
        {"session": session_id},
        str,
    )


async def _too_few(conn: Connection, session_id: CheckoutSessionId) -> bool:
    """Whether a line's variant is gone, its shop left, or not enough of it is left,
    beside the other lines that draw on the same pool. Read as `left_now` is."""
    lines = await fetch_all(
        conn,
        """
        SELECT l.variant_id, l.quantity, EXISTS (
          SELECT 1 FROM variant v JOIN shop_connection c ON c.id = v.connection_id
          WHERE v.id = l.variant_id AND c.state <> 'uninstalled'
        ) AS there, (
          SELECT v.stock_pool_id FROM variant v
          WHERE v.id = l.variant_id AND NOT EXISTS (
            SELECT 1 FROM storefront_quantity q
            WHERE q.connection_id = v.connection_id AND q.quantity IS NOT NULL
              AND (q.variant_id = v.id OR q.variant_id IS NULL)
              AND NOT EXISTS (
                SELECT 1 FROM storefront_quantity n
                WHERE n.connection_id = q.connection_id AND n.number > q.number
                  AND n.variant_id IS NOT DISTINCT FROM q.variant_id
              )
          )
        ) AS from_pool
        FROM checkout_session_line l WHERE l.session_id = %(session)s
        ORDER BY l.session_id, l.line_no
        """,
        {"session": session_id},
        _LineRow,
    )
    wanted: dict[StockPoolId, int] = {}
    for line in lines:
        if not line.there:
            return True
        quantity = line.quantity
        if line.from_pool is not None:
            quantity += wanted.get(line.from_pool, 0)
            wanted[line.from_pool] = quantity
        left = await left_now(conn, line.variant_id)
        if left is not None and left < quantity:
            return True
    return False


async def pay_for(
    conn: Connection,
    session_id: CheckoutSessionId,
    now: datetime,
    rng: random.Random,
    *,
    alone: bool = True,
) -> str:
    """The pay step. The worker then asks the PSP, whose page `answer_payments` answers
    in some runs, or nobody does. `alone`: nothing else runs at this moment, such as
    another payment that ends, which gives back what it took without waiting for this
    one, or the deletion of its shop."""
    async with transaction(conn):
        option = await first_option(conn, session_id)
        # None: others change it meanwhile, so it says nothing of what `pay` finds.
        too_few = await _too_few(conn, session_id) if alone else None
        paid = await pay(conn, session_id, option, "card", CART_URL, BUYER, now, rng)
        in_shop = (await session_by_id(conn, session_id)).connection_id is not None
        state = None if in_shop else await _state_of(conn, session_id)
        # Of a checkout in a shop that shop alone counts.
        with_our_app = await one_value(
            conn,
            """
            SELECT count(*) FROM shop_connection c
            JOIN checkout_session s ON s.merchant_id = c.merchant_id
            WHERE s.id = %(session)s AND c.state <> %(uninstalled)s
              AND (s.connection_id IS NULL OR s.connection_id = c.id)
            """,
            {"session": session_id, "uninstalled": ConnectionState.UNINSTALLED},
            int,
        )
        match paid:
            case Paying():
                open_now = (StorefrontState.LIVE, StorefrontState.PAUSED)
                assert in_shop or state in open_now, state
                assert with_our_app > 0, "paid at a merchant without a shop"
                held_back = await _took_what_is_held_back(conn, session_id)
                assert not held_back, "sold what its merchant does not have"
                assert not too_few, "sold more than there is"
                return "a checkout can be paid"
            case NotPayable(reason="storefront_closed"):
                assert state in (StorefrontState.CLOSED, StorefrontState.PREVIEW), state
                return "no payment: the storefront closed"
            case NotPayable(reason="shop_left"):
                assert in_shop and with_our_app == 0, session_id
                return "no payment: its shop left"
            case NotPayable(reason="sold_out"):
                assert too_few is not False, "refused for nothing"
                return "no payment: sold out"
            case NotPayable(reason=reason):
                assert reason in ("session_over", "quote_lapsed", "not_quoted"), reason
                return f"no payment: {reason}"
            case AlreadyPaying():
                return "no payment: under way already"


async def _took_what_is_held_back(
    conn: Connection, session_id: CheckoutSessionId
) -> bool:
    """Whether the payment just started took, of the shop's stock, what its merchant
    said it does not have."""
    return await has_row(
        conn,
        """
        SELECT 1 FROM stock_taking t JOIN payment_attempt a ON a.id = t.attempt_id
        WHERE a.session_id = %(session)s AND a.state = 'requested'
          AND t.quantity_id IS NULL
          AND EXISTS (SELECT 1 FROM stock_hold h
                      WHERE h.stock_pool_id = t.stock_pool_id AND h.released_at IS NULL)
        """,
        {"session": session_id},
    )


async def answer_payments(
    conn: Connection, control: httpx2.AsyncClient, picks: random.Random
) -> None:
    """One buyer whom the PSP waits for pays, is declined or lets it lapse."""
    waiting = await all_values(
        conn,
        "SELECT id FROM fake_vendor.psp_fake_payment"
        " WHERE status = 'requires_action' ORDER BY id",
        {},
        str,
    )
    if waiting:
        outcome = picks.choice(("paid", "declined", "declined", "expired"))
        chosen = picks.choice(waiting)
        response = await control.post(
            f"http://mor/_fake/psp/acct/payments/{chosen}/release",
            json={"outcome": outcome, "push": "once"},
        )
        # 409: it was answered or cancelled at the same moment.
        assert response.status_code in (200, 409), response.text
