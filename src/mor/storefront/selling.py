"""A checkout session from a cart (docs/design-storefront.md §6), of our storefront or
of the merchant's own shop (`mor.extension.checkouts`), made by the same
`create_session` as the API's. Decided under the cart's or the shop's row lock and then
the merchant's, shared: every write that bears on what may be sold takes that lock, and
so does a shop that leaves, so what is sold is sellable at that moment. Never
commits."""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from mor.audit import Actor, ActorKind
from mor.catalog.boxes import box_for, packed
from mor.catalog.needs import (
    Need,
    category_of,
    customs_facts,
    merchant_price,
    needs_of,
)
from mor.catalog.quantities import available_for_line
from mor.catalog.records import Product, Variant, main_text
from mor.catalog.seller_catalog import (
    SellerCatalog,
    categories_of,
    chosen_category,
    read_seller_catalog,
)
from mor.checkout.countries import open_for
from mor.checkout.records import (
    AfterPayment,
    CheckoutSession,
    Customs,
    SessionDraft,
    SoldLine,
)
from mor.checkout.sessions import create_session
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CountryCode,
    ShopConnectionId,
    StockPoolId,
    StorefrontId,
    VariantId,
)
from mor.markets.store import market_in_force
from mor.merchants.records import Merchant
from mor.merchants.store import read_merchant, share_merchant
from mor.storefront.carts import name_session
from mor.storefront.records import CartItem, LockedCart, StorefrontState
from mor.storefront.store import storefront_by_id


# No account: whoever holds the cart's cookie.
BUYER = Actor(ActorKind.SYSTEM, ActorId("buyer"))


@dataclass(frozen=True)
class NotSelling:
    """The storefront starts no checkout now, or we have no market data."""


@dataclass(frozen=True)
class EmptyCart:
    pass


@dataclass(frozen=True)
class Gone:
    """The shop has it no more."""

    variant_id: VariantId


@dataclass(frozen=True)
class NotSellable:
    variant_id: VariantId
    needs: tuple[Need, ...]


@dataclass(frozen=True)
class TooFew:
    variant_id: VariantId
    left: int


type LineRefusal = Gone | NotSellable | TooFew


@dataclass(frozen=True)
class LinesRefused:
    """Each line that stands in the way."""

    lines: tuple[LineRefusal, ...]


@dataclass(frozen=True)
class TooHeavy:
    """Each line fits a box, and all together none: order fewer items."""

    goods_g: int


@dataclass(frozen=True)
class NotSoldThere:
    """Some of it may not be sent to the buyer's country."""

    country: CountryCode


type NoCheckout = NotSelling | EmptyCart | LinesRefused | TooHeavy | NotSoldThere


@dataclass(frozen=True)
class Offer:
    product: Product
    variant: Variant


def offers_of(catalog: SellerCatalog) -> dict[VariantId, Offer]:
    found: dict[VariantId, Offer] = {}
    for product in catalog.products:
        for variant in product.variants:
            found[variant.id] = Offer(product, variant)
    return found


def line_name(offer: Offer) -> str:
    title = main_text(offer.product.details).title
    options = " / ".join(offer.variant.details.option_values)
    return f"{title} ({options})" if options else title


def _sold(catalog: SellerCatalog, offer: Offer, quantity: int) -> SoldLine:
    """For one that needs nothing: `needs_of` names each of these that is missing."""
    product, details = offer.product.details, offer.variant.details
    facts = customs_facts(catalog.facts.defaults, product, details)
    chosen = chosen_category(catalog, offer.product)
    category = category_of(catalog.facts, details, chosen)
    price = merchant_price(catalog.facts, offer.product, details)
    assert facts.weight_g is not None
    assert facts.origin_country is not None
    assert facts.maker_id is not None
    assert category is not None
    assert price is not None
    assert details.merchant_sku is not None
    code = catalog.sku_codes[details.merchant_sku]
    description = main_text(product).title
    if product.material is not None:
        description = f"{description}, {product.material}"
    return SoldLine(
        name=line_name(offer),
        quantity=quantity,
        unit_price=price,
        category=category,
        merchant_sku=details.merchant_sku,
        customs=Customs(
            description=description,
            origin_country=facts.origin_country,
            weight_g=facts.weight_g,
            hs_code=code.hs_code,
            merchant_hs_code=details.merchant_hs_code,
        ),
        classification_id=code.id,
        maker_id=facts.maker_id,
        variant_id=offer.variant.id,
    )


@dataclass(frozen=True)
class Goods:
    lines: tuple[SoldLine, ...]
    goods_g: int


def goods_of(
    catalog: SellerCatalog, items: Sequence[CartItem]
) -> Goods | EmptyCart | LinesRefused:
    """Pure: what the cart holds as it would be sold."""
    if not items:
        return EmptyCart()
    offers = offers_of(catalog)
    refused: list[LineRefusal] = []
    lines: list[SoldLine] = []
    used: dict[StockPoolId, int] = {}
    goods_g = 0
    for item in items:
        offer = offers.get(item.variant_id)
        if offer is None:
            refused.append(Gone(item.variant_id))
            continue
        chosen = chosen_category(catalog, offer.product)
        needs = needs_of(catalog.facts, offer.product, offer.variant, chosen)
        if needs:
            refused.append(NotSellable(item.variant_id, needs))
            continue
        left = available_for_line(
            catalog.facts.supplies[item.variant_id], item.quantity, used
        )
        if left is not None and left < item.quantity:
            refused.append(TooFew(item.variant_id, left))
            continue
        line = _sold(catalog, offer, item.quantity)
        goods_g += line.customs.weight_g * item.quantity
        lines.append(line)
    if refused:
        return LinesRefused(tuple(refused))
    return Goods(tuple(lines), goods_g)


@dataclass(frozen=True, kw_only=True)
class Wanted:
    """What a buyer takes to checkout, and from where: a storefront or a shop."""

    items: tuple[CartItem, ...]
    country: CountryCode  # where it said to live; it may choose another at checkout
    cart_url: str  # where a buyer who turns back, or whose checkout is over, goes
    storefront_id: StorefrontId | None
    connection_id: ShopConnectionId | None
    thank_you_url: str | None  # a shop's own page for who paid; None: ours
    framed_by: str | None  # the origin of the page that may frame it


async def sell(
    conn: Connection,
    seller: Merchant,
    wanted: Wanted,
    now: datetime,
    rng: random.Random,
) -> CheckoutSession | NoCheckout:
    """Under the merchant's lock, shared. A refusal comes before the first write."""
    market = await market_in_force(conn)
    if market is None:
        return NotSelling()
    catalog = await read_seller_catalog(conn, seller, categories_of(market))
    goods = goods_of(catalog, wanted.items)
    if not isinstance(goods, Goods):
        return goods
    categories = {line.category for line in goods.lines}
    if wanted.country not in open_for(market, categories, now.date()):
        return NotSoldThere(wanted.country)
    box = box_for(catalog.facts.boxes, goods.goods_g)
    if box is None:
        return TooHeavy(goods.goods_g)
    return_url, after_payment = wanted.cart_url, AfterPayment.OUR_PAGE
    if wanted.thank_you_url is not None:
        return_url, after_payment = wanted.thank_you_url, AfterPayment.MERCHANT_PAGE
    return await create_session(
        conn,
        seller.id,
        SessionDraft(
            lines=goods.lines,
            parcel=packed(box, goods.goods_g),
            merchant_reference=None,
            return_url=return_url,
            cancel_url=wanted.cart_url,
            after_payment=after_payment,
            storefront_id=wanted.storefront_id,
            connection_id=wanted.connection_id,
            country=wanted.country,
            framed_by=wanted.framed_by,
        ),
        BUYER,
        now,
        rng,
    )


async def start_checkout(
    conn: Connection,
    cart: LockedCart,
    country: CountryCode,
    cart_url: str,
    now: datetime,
    rng: random.Random,
) -> CheckoutSession | NoCheckout:
    storefront = await storefront_by_id(conn, cart.storefront_id)
    await share_merchant(conn, storefront.merchant_id)
    # Read again: it may have changed before the lock was ours.
    storefront = await storefront_by_id(conn, cart.storefront_id)
    match storefront.state:
        case StorefrontState.LIVE:
            pass
        case StorefrontState.PREVIEW | StorefrontState.PAUSED | StorefrontState.CLOSED:
            return NotSelling()
    session = await sell(
        conn,
        await read_merchant(conn, storefront.merchant_id),
        Wanted(
            items=cart.items,
            country=country,
            cart_url=cart_url,
            storefront_id=storefront.id,
            connection_id=None,
            thank_you_url=None,
            framed_by=None,
        ),
        now,
        rng,
    )
    if isinstance(session, CheckoutSession):
        await name_session(conn, cart, session.id)
    return session
