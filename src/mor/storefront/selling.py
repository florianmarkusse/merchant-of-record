"""A checkout session from a cart (docs/design-storefront.md §6), made by the same
`create_session` as the API's. Decided under the cart's row lock and then the
merchant's, shared: every write that bears on what may be sold takes that lock, and so
does a shop that leaves, so what is sold is sellable at that moment. Never commits."""

import random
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
from mor.catalog.records import Product, Variant, main_text
from mor.catalog.seller_catalog import (
    SellerCatalog,
    categories_of,
    chosen_category,
    read_seller_catalog,
)
from mor.checkout.records import (
    AfterPayment,
    CheckoutSession,
    Customs,
    SessionDraft,
    SoldLine,
)
from mor.checkout.sessions import create_session
from mor.db.connect import Connection
from mor.ids import ActorId, VariantId
from mor.markets.store import market_in_force
from mor.merchants.store import read_merchant, share_merchant
from mor.storefront.carts import name_session
from mor.storefront.records import LockedCart, StorefrontState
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
    stock: int


type LineRefusal = Gone | NotSellable | TooFew


@dataclass(frozen=True)
class LinesRefused:
    """Each line that stands in the way."""

    lines: tuple[LineRefusal, ...]


@dataclass(frozen=True)
class TooHeavy:
    """Each line fits a box, and all together none: order fewer items."""

    goods_g: int


type NoCheckout = NotSelling | EmptyCart | LinesRefused | TooHeavy


@dataclass(frozen=True)
class _Offer:
    product: Product
    variant: Variant


def _offers(catalog: SellerCatalog) -> dict[VariantId, _Offer]:
    found: dict[VariantId, _Offer] = {}
    for product in catalog.products:
        for variant in product.variants:
            found[variant.id] = _Offer(product, variant)
    return found


def _line_name(offer: _Offer) -> str:
    title = main_text(offer.product.details).title
    options = " / ".join(offer.variant.details.option_values)
    return f"{title} ({options})" if options else title


def _sold(catalog: SellerCatalog, offer: _Offer, quantity: int) -> SoldLine:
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
        name=_line_name(offer),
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
    )


@dataclass(frozen=True)
class Goods:
    lines: tuple[SoldLine, ...]
    goods_g: int


def goods_of(
    catalog: SellerCatalog, cart: LockedCart
) -> Goods | EmptyCart | LinesRefused:
    """Pure: what the cart holds as it would be sold."""
    if not cart.items:
        return EmptyCart()
    offers = _offers(catalog)
    refused: list[LineRefusal] = []
    lines: list[SoldLine] = []
    goods_g = 0
    for item in cart.items:
        offer = offers.get(item.variant_id)
        if offer is None:
            refused.append(Gone(item.variant_id))
            continue
        details = offer.variant.details
        chosen = chosen_category(catalog, offer.product)
        needs = needs_of(catalog.facts, offer.product, details, chosen)
        if needs:
            refused.append(NotSellable(item.variant_id, needs))
            continue
        if details.stock is not None and details.stock < item.quantity:
            refused.append(TooFew(item.variant_id, details.stock))
            continue
        line = _sold(catalog, offer, item.quantity)
        goods_g += line.customs.weight_g * item.quantity
        lines.append(line)
    if refused:
        return LinesRefused(tuple(refused))
    return Goods(tuple(lines), goods_g)


async def start_checkout(
    conn: Connection,
    cart: LockedCart,
    cart_url: str,
    now: datetime,
    rng: random.Random,
) -> CheckoutSession | NoCheckout:
    """`cart_url`: where a buyer who turns back, or whose checkout is over, goes. A
    refusal comes before the first write."""
    storefront = await storefront_by_id(conn, cart.storefront_id)
    await share_merchant(conn, storefront.merchant_id)
    # Read again: it may have changed before the lock was ours.
    storefront = await storefront_by_id(conn, cart.storefront_id)
    match storefront.state:
        case StorefrontState.LIVE:
            pass
        case StorefrontState.PREVIEW | StorefrontState.PAUSED | StorefrontState.CLOSED:
            return NotSelling()
    market = await market_in_force(conn)
    if market is None:
        return NotSelling()
    seller = await read_merchant(conn, storefront.merchant_id)
    assert seller is not None, "the storefront's foreign key"
    catalog = await read_seller_catalog(conn, seller, categories_of(market))
    goods = goods_of(catalog, cart)
    if not isinstance(goods, Goods):
        return goods
    box = box_for(catalog.facts.boxes, goods.goods_g)
    if box is None:
        return TooHeavy(goods.goods_g)
    session = await create_session(
        conn,
        seller.id,
        SessionDraft(
            lines=goods.lines,
            parcel=packed(box, goods.goods_g),
            merchant_reference=None,
            return_url=cart_url,
            cancel_url=cart_url,
            after_payment=AfterPayment.OUR_PAGE,
            storefront_id=storefront.id,
        ),
        BUYER,
        now,
        rng,
    )
    await name_session(conn, cart, session.id)
    return session
