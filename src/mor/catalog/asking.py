"""Asking the vendors and carriers for what one product's estimate in a country lacks
(docs/design-storefront.md §6), from its staff page or its merchant's own, within the
merchant's daily limit. The worker makes the calls. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime

from mor.audit import Actor
from mor.catalog.abroad import request_for_one
from mor.catalog.records import Product, Variant
from mor.catalog.seller_catalog import (
    categories_of,
    chosen_category,
    product_of_id,
    read_seller_catalog,
)
from mor.checkout.countries import sold_into
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import CountryCode, ProductId, VariantId
from mor.markets.store import market_in_force
from mor.merchants.records import Merchant
from mor.quote.build import InputsMissing
from mor.quote.estimates import (
    LimitReached,
    ask_within_limit,
    estimate,
    storefront_limit,
)
from mor.quote.inputs import Asked
from mor.quote.refusals import Refusal


@dataclass(frozen=True)
class NoSuchChoice:
    """No such product or variant of the merchant, or no country we sell into."""


@dataclass(frozen=True)
class CannotPrice:
    """The variant lacks what a price needs."""


@dataclass(frozen=True)
class NothingToAsk:
    """The estimate is there, or is refused whatever a vendor says."""


type AskOutcome = (
    Asked | LimitReached | Refusal | NoSuchChoice | CannotPrice | NothingToAsk
)


def _variant_of(product: Product, variant_id: VariantId) -> Variant | None:
    for variant in product.variants:
        if variant.id == variant_id:
            return variant
    return None


async def ask_abroad(
    conn: Connection,
    seller: Merchant,
    product_id: ProductId,
    variant_id: VariantId,
    country: CountryCode,
    environment: Environment,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> AskOutcome:
    """For one of the variant. Anything but `Asked` may come after a write: the caller
    rolls back."""
    market = await market_in_force(conn)
    if market is None or country not in sold_into(market, now.date()):
        return NoSuchChoice()
    catalog = await read_seller_catalog(conn, seller, categories_of(market))
    product = product_of_id(catalog, product_id)
    if product is None:
        return NoSuchChoice()
    variant = _variant_of(product, variant_id)
    if variant is None:
        return NoSuchChoice()
    chosen = chosen_category(catalog, product)
    wanted = request_for_one(catalog.facts, product, variant, chosen, country, now)
    if wanted is None:
        return CannotPrice()
    missing = await estimate(conn, market, wanted, environment)
    if not isinstance(missing, InputsMissing):
        return NothingToAsk()
    limit = storefront_limit(seller.kyb_state)
    return await ask_within_limit(conn, seller.id, limit, missing, actor, now, rng)
