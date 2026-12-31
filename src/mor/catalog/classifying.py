"""Our code for a product, applied to each of its SKUs (docs/design-storefront.md
§4). One row per decision, append-only, the newest in force, with what it was
decided from as that read then: a labelled example for whatever suggests codes.
Never commits."""

import hashlib
import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, fetch_one

from mor.audit import Actor
from mor.catalog.records import Product, main_text
from mor.catalog.store import lock_product, products_of
from mor.catalog.suggestions import Suggestion, merchant_codes, suggestions_in_force
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    ClassificationSuggestionId,
    HsCode,
    MerchantId,
    MerchantSku,
    ProductClassificationId,
    ProductId,
    StockPoolId,
    new_uuid7,
)
from mor.merchants.classifications import classify, withdraw
from mor.merchants.store import lock_merchant


@dataclass(frozen=True, kw_only=True)
class Evidence:
    """What a code is decided from."""

    title: str
    description: str
    product_type: str | None
    material: str | None
    merchant_hs_codes: tuple[HsCode, ...]


@dataclass(frozen=True, kw_only=True)
class ProductClassification:
    id: ProductClassificationId
    number: int
    hs_code: HsCode
    evidence: Evidence
    created_at: datetime
    actor_id: ActorId


@dataclass(frozen=True)
class Classified:
    skus: tuple[MerchantSku, ...]
    left_out: tuple[MerchantSku, ...]  # other goods carry them too
    # One good in several listings, not all of them with this code yet: it has none.
    waiting: tuple[MerchantSku, ...]


@dataclass(frozen=True)
class ChangedSince:
    """The product, a suggestion or its code is not what the person was shown."""


def evidence_of(product: Product) -> Evidence:
    text = main_text(product.details)
    return Evidence(
        title=text.title,
        description=text.description,
        product_type=product.details.product_type,
        material=product.details.material,
        merchant_hs_codes=merchant_codes(product.variants),
    )


@dataclass(frozen=True)
class _Shown:
    evidence: Evidence
    decision: int  # the number in force, 0 for none
    suggestions: tuple[ClassificationSuggestionId, ...]


def shown_as(
    product: Product,
    suggestions: list[Suggestion],
    in_force: ProductClassification | None,
) -> str:
    """All that a person decides on as one short text, which the form brings back."""
    suggestion_ids: list[ClassificationSuggestionId] = []
    for suggestion in suggestions:
        suggestion_ids.append(suggestion.id)
    shown = _Shown(
        evidence_of(product),
        0 if in_force is None else in_force.number,
        tuple(suggestion_ids),
    )
    return hashlib.sha256(repr(shown).encode()).hexdigest()


async def classify_product(
    conn: Connection,
    merchant_id: MerchantId,
    product_id: ProductId,
    hs_code: HsCode,
    shown: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Classified | ChangedSince:
    """The product's code from now, and a `sku_classification` for each of its SKUs.
    A SKU that another product carries too gets none, as the code would hold for
    that one as well, unless both list the same good (`_settle_code`). Decided under
    the merchant's lock, which numbers the SKUs' rows, and the product's, against what
    `shown` says the person saw. The caller knows the product is the merchant's."""
    await lock_merchant(conn, merchant_id)
    product_known = await lock_product(conn, product_id)
    if not product_known:
        return ChangedSince()  # deleted with its shop since the caller read it
    product: Product | None = None
    for found in await products_of(conn, merchant_id):
        if found.id == product_id:
            product = found
    if product is None:
        return ChangedSince()  # its shop removed it since the caller read it
    suggestions = (await suggestions_in_force(conn, merchant_id)).get(product_id, [])
    in_force = (await product_codes_in_force(conn, merchant_id)).get(product_id)
    if shown != shown_as(product, suggestions, in_force):
        return ChangedSince()
    evidence = evidence_of(product)
    decision_id = ProductClassificationId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO product_classification
          (id, product_id, number, hs_code, title, description, product_type,
           material, merchant_hs_codes, created_at, actor_kind, actor_id)
        VALUES
          (%(id)s, %(product)s, %(number)s, %(hs_code)s, %(title)s,
           %(description)s, %(product_type)s, %(material)s, %(merchant_hs_codes)s,
           %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": decision_id,
            "product": product_id,
            "number": 1 if in_force is None else in_force.number + 1,
            "hs_code": hs_code,
            "title": evidence.title,
            "description": evidence.description,
            "product_type": evidence.product_type,
            "material": evidence.material,
            "merchant_hs_codes": list(evidence.merchant_hs_codes),
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    for suggestion in suggestions:
        await conn.execute(
            """
            INSERT INTO product_classification_suggestion
              (product_id, product_classification_id, suggestion_id)
            VALUES (%(product)s, %(decision)s, %(suggestion)s)
            """,
            {
                "product": product_id,
                "decision": decision_id,
                "suggestion": suggestion.id,
            },
        )
    carried: list[MerchantSku] = []  # each once, in the order of its variants
    for variant in product.variants:
        sku = variant.details.merchant_sku
        if sku is not None and sku not in carried:
            carried.append(sku)
    carriers = await carriers_of(conn, merchant_id, carried)
    skus: list[MerchantSku] = []
    left_out: list[MerchantSku] = []
    waiting: list[MerchantSku] = []
    for sku in carried:
        if not carriers[sku].one_good:
            left_out.append(sku)
        elif await _settle_code(
            conn, merchant_id, sku, carriers[sku].product_ids, actor, now, rng
        ):
            skus.append(sku)
        else:
            waiting.append(sku)
    return Classified(tuple(skus), tuple(left_out), tuple(waiting))


@dataclass(frozen=True)
class CarriedBy:
    """Which of a merchant's products carry a SKU."""

    product_ids: frozenset[ProductId]
    one_good: bool  # one product at most, or listings that draw on one stock pool


type Carriers = dict[MerchantSku, CarriedBy]


@dataclass(frozen=True)
class _CarrierRow:
    merchant_sku: MerchantSku
    product_id: ProductId
    stock_pool_id: StockPoolId


async def carriers_of(
    conn: Connection, merchant_id: MerchantId, skus: list[MerchantSku]
) -> Carriers:
    """The merchant's products that carry each of these SKUs, none for some. It stands
    still under the merchant's lock, which whoever changes a shop's product takes."""
    rows = await fetch_all(
        conn,
        """
        SELECT DISTINCT v.merchant_sku, p.id AS product_id, v.stock_pool_id
        FROM variant v JOIN product p ON p.id = v.product_id
        WHERE p.merchant_id = %(merchant)s AND v.merchant_sku = ANY(%(skus)s)
        ORDER BY v.merchant_sku, p.id, v.stock_pool_id
        """,
        {"merchant": merchant_id, "skus": skus},
        _CarrierRow,
    )
    product_ids: dict[MerchantSku, set[ProductId]] = {}
    pool_ids: dict[MerchantSku, set[StockPoolId]] = {}
    for row in rows:
        product_ids.setdefault(row.merchant_sku, set()).add(row.product_id)
        pool_ids.setdefault(row.merchant_sku, set()).add(row.stock_pool_id)
    carriers: Carriers = {}
    for sku in skus:
        theirs = product_ids.get(sku, set())
        one_good = len(theirs) <= 1 or len(pool_ids[sku]) == 1
        carriers[sku] = CarriedBy(frozenset(theirs), one_good)
    return carriers


@dataclass(frozen=True)
class _SkuCode:
    hs_code: HsCode | None
    decided_by: ProductClassificationId | None
    decided_for: ProductId | None  # None: set for the SKU alone


async def _newest_code(
    conn: Connection, merchant_id: MerchantId, sku: MerchantSku
) -> _SkuCode | None:
    return await fetch_one(
        conn,
        """
        SELECT k.hs_code, k.product_classification_id AS decided_by,
               c.product_id AS decided_for
        FROM sku_classification k
        LEFT JOIN product_classification c ON c.id = k.product_classification_id
        WHERE k.merchant_id = %(merchant)s AND k.merchant_sku = %(sku)s
        ORDER BY k.number DESC LIMIT 1
        """,
        {"merchant": merchant_id, "sku": sku},
        _SkuCode,
    )


@dataclass(frozen=True)
class _Decision:
    id: ProductClassificationId
    hs_code: HsCode


async def _settle_code(
    conn: Connection,
    merchant_id: MerchantId,
    sku: MerchantSku,
    product_ids: frozenset[ProductId],
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> bool:
    """The code of a SKU that names one good, in one listing or several: the one that
    all these products were classified with, and none while they differ or one has
    none. A code set for the SKU alone holds while none of them has one. Whether it now
    has the products' code. Under the merchant's lock."""
    decisions = await fetch_all(
        conn,
        """
        SELECT DISTINCT ON (product_id) id, hs_code FROM product_classification
        WHERE product_id = ANY(%(products)s)
        ORDER BY product_id, number DESC
        """,
        {"products": sorted(product_ids)},
        _Decision,
    )
    newest = await _newest_code(conn, merchant_id, sku)
    codes = {decision.hs_code for decision in decisions}
    if len(decisions) == len(product_ids) and len(codes) == 1:
        by = {decision.id for decision in decisions}
        if newest is None or newest.decided_by not in by:
            decision = decisions[0]
            await classify(
                conn,
                merchant_id,
                sku,
                decision.hs_code,
                actor,
                now,
                rng,
                decided_by=decision.id,
            )
        return True
    if newest is None or newest.hs_code is None:
        return False
    if decisions or newest.decided_for is not None:
        await withdraw(conn, merchant_id, sku, actor, now, rng)
    return False


async def follow_the_products(
    conn: Connection,
    merchant_id: MerchantId,
    before: Carriers,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The codes of the SKUs in `before`, after a product that carries or carried them
    was written. One that now names another product, or one good in other listings, by
    joining it or by the end of a clash, gets their code. Where they have none, a code
    set for another product no longer holds. Under the merchant's lock."""
    after = await carriers_of(conn, merchant_id, sorted(before))
    for sku in sorted(before):
        now_by = after[sku]
        if now_by == before[sku] or not now_by.product_ids or not now_by.one_good:
            continue
        await _settle_code(conn, merchant_id, sku, now_by.product_ids, actor, now, rng)


@dataclass(frozen=True, kw_only=True)
class _DecisionRow:
    id: ProductClassificationId
    product_id: ProductId
    number: int
    hs_code: HsCode
    title: str
    description: str
    product_type: str | None
    material: str | None
    merchant_hs_codes: list[HsCode]
    created_at: datetime
    actor_id: ActorId


async def product_codes_in_force(
    conn: Connection, merchant_id: MerchantId
) -> dict[ProductId, ProductClassification]:
    """The decision in force for each of the merchant's products that has one."""
    rows = await fetch_all(
        conn,
        """
        SELECT DISTINCT ON (c.product_id)
               c.id, c.product_id, c.number, c.hs_code, c.title, c.description,
               c.product_type, c.material, c.merchant_hs_codes, c.created_at,
               c.actor_id
        FROM product_classification c
        JOIN product p ON p.id = c.product_id
        WHERE p.merchant_id = %(merchant)s
        ORDER BY c.product_id, c.number DESC
        """,
        {"merchant": merchant_id},
        _DecisionRow,
    )
    in_force: dict[ProductId, ProductClassification] = {}
    for row in rows:
        in_force[row.product_id] = ProductClassification(
            id=row.id,
            number=row.number,
            hs_code=row.hs_code,
            evidence=Evidence(
                title=row.title,
                description=row.description,
                product_type=row.product_type,
                material=row.material,
                merchant_hs_codes=tuple(row.merchant_hs_codes),
            ),
            created_at=row.created_at,
            actor_id=row.actor_id,
        )
    return in_force
