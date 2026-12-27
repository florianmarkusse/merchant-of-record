"""What a storefront shows of its merchant's catalog in one country, and what a cart
would cost there (docs/design-storefront.md §6). Prices come from the catalog we hold,
by the quote's own functions. It only reads; `ask_for_cart` alone asks vendors and
carriers, within the merchant's daily limit. Never commits."""

import random
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from mor.catalog.abroad import request_for_one
from mor.catalog.needs import Need, needs_of
from mor.catalog.prices import (
    CartLine,
    LinesLack,
    NoBoxFits,
    cart_request,
    goods_price,
)
from mor.catalog.records import Product, ProductState, Variant
from mor.catalog.seller_catalog import SellerCatalog, chosen_category
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import CountryCode, VariantId
from mor.markets.records import MarketSet
from mor.money.amount import Money
from mor.quote.build import InputsMissing, Quote, QuoteRequest
from mor.quote.estimates import (
    LimitReached,
    ask_within_limit,
    estimate,
    storefront_limit,
)
from mor.quote.inputs import Asked, new_asks
from mor.quote.refusals import Refusal
from mor.storefront.records import Cart
from mor.storefront.selling import (
    BUYER,
    Gone,
    LineRefusal,
    LinesRefused,
    NotSellable,
    Offer,
    goods_of,
    offers_of,
)


@dataclass(frozen=True, kw_only=True)
class View:
    """Where a visitor looks from. `preview` shows what is not sold yet too."""

    country: CountryCode
    environment: Environment
    now: datetime
    preview: bool


@dataclass(frozen=True)
class ShownVariant:
    variant: Variant
    price: Money | None  # the goods with our fees inside; None in a preview alone
    needs: tuple[Need, ...]  # what keeps buyers from seeing it; empty but in a preview


@dataclass(frozen=True)
class ShownProduct:
    product: Product
    variants: tuple[ShownVariant, ...]  # at least one


def _shown_variant(
    catalog: SellerCatalog,
    market: MarketSet,
    product: Product,
    variant: Variant,
    view: View,
) -> ShownVariant | None:
    chosen = chosen_category(catalog, product)
    needs = needs_of(catalog.facts, product, variant.details, chosen)
    request = request_for_one(
        catalog.facts, product, variant, chosen, view.country, view.now
    )
    price: Money | None = None
    if request is not None:
        priced = goods_price(market, request, view.environment)
        if isinstance(priced, Money):
            price = priced
    if not view.preview and (needs or price is None):
        return None
    return ShownVariant(variant, price, needs)


def shown_product(
    catalog: SellerCatalog, market: MarketSet, product: Product, view: View
) -> ShownProduct | None:
    """None: a visitor does not see it."""
    if product.details.state != ProductState.ACTIVE:
        return None
    variants: list[ShownVariant] = []
    for variant in product.variants:
        shown = _shown_variant(catalog, market, product, variant, view)
        if shown is not None:
            variants.append(shown)
    return ShownProduct(product, tuple(variants)) if variants else None


def shown_products(
    catalog: SellerCatalog, market: MarketSet, view: View
) -> tuple[ShownProduct, ...]:
    shown: list[ShownProduct] = []
    for product in catalog.products:
        found = shown_product(catalog, market, product, view)
        if found is not None:
            shown.append(found)
    return tuple(shown)


# --- the cart ------------------------------------------------------------------------


@dataclass(frozen=True)
class NoTotal:
    """The cart is empty, or a line stands in the way."""


@dataclass(frozen=True)
class ShownCart:
    offers: Mapping[VariantId, Offer]  # the merchant's, for the lines' names
    refused: Mapping[VariantId, LineRefusal]
    whole: Quote | Refusal | InputsMissing | NoBoxFits | NoTotal


def _refused(
    catalog: SellerCatalog, cart: Cart, offers: Mapping[VariantId, Offer], view: View
) -> dict[VariantId, LineRefusal]:
    """The lines that checkout would refuse; in a preview, where nothing is sold, only
    what the shop has no more."""
    refused: dict[VariantId, LineRefusal] = {}
    if view.preview:
        for item in cart.items:
            if item.variant_id not in offers:
                refused[item.variant_id] = Gone(item.variant_id)
        return refused
    goods = goods_of(catalog, cart)
    if isinstance(goods, LinesRefused):
        for line in goods.lines:
            refused[line.variant_id] = line
    return refused


async def shown_cart(
    conn: Connection,
    market: MarketSet,
    catalog: SellerCatalog,
    cart: Cart | None,
    view: View,
) -> ShownCart:
    offers = offers_of(catalog)
    if cart is None or not cart.items:
        return ShownCart(offers, {}, NoTotal())
    refused = _refused(catalog, cart, offers, view)
    if refused:
        return ShownCart(offers, refused, NoTotal())
    lines: list[CartLine] = []
    for item in cart.items:
        offer = offers[item.variant_id]
        lines.append(
            CartLine(
                product=offer.product,
                variant=offer.variant,
                chosen=chosen_category(catalog, offer.product),
                quantity=item.quantity,
            )
        )
    request = cart_request(catalog.facts, tuple(lines), view.country, view.now)
    match request:
        case LinesLack(lines=lacking):
            for line in lacking:
                refused[line.variant_id] = NotSellable(line.variant_id, line.needs)
            return ShownCart(offers, refused, NoTotal())
        case NoBoxFits():
            return ShownCart(offers, {}, request)
        case QuoteRequest():
            whole = await estimate(conn, market, request, view.environment)
            return ShownCart(offers, {}, whole)


async def ask_for_cart(
    conn: Connection,
    catalog: SellerCatalog,
    shown: ShownCart,
    now: datetime,
    rng: random.Random,
) -> Asked | LimitReached | Refusal | None:
    """Ask for what the cart's total lacks; None if nothing new is. Anything but `Asked`
    may come after a write: the caller rolls back."""
    if not isinstance(shown.whole, InputsMissing) or new_asks(shown.whole) == 0:
        return None
    seller = catalog.seller
    limit = storefront_limit(seller.kyb_state)
    return await ask_within_limit(conn, seller.id, limit, shown.whole, BUYER, now, rng)
