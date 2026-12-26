"""Our code for a product, applied to each of its SKUs (docs/design-storefront.md
§4). One row per decision, append-only, the newest in force, with what it was
decided from as that read then: a labelled example for whatever suggests codes.
Never commits."""

import hashlib
import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all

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
    new_uuid7,
)
from mor.merchants.classifications import classify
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
    left_out: tuple[MerchantSku, ...]  # another product carries them too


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
        merchant_hs_codes=merchant_codes(product),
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
    that one as well. Decided under the merchant's lock, which numbers the SKUs'
    rows, and the product's, against what `shown` says the person saw. The caller
    knows the product is the merchant's."""
    merchant_known = await lock_merchant(conn, merchant_id)
    product_known = await lock_product(conn, product_id)
    assert merchant_known and product_known, "the caller read both"
    products = await products_of(conn, merchant_id)
    product: Product | None = None
    others: set[MerchantSku] = set()
    for found in products:
        if found.id == product_id:
            product = found
            continue
        for variant in found.variants:
            if variant.details.merchant_sku is not None:
                others.add(variant.details.merchant_sku)
    assert product is not None, "the caller read the product as this merchant's"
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
    skus: list[MerchantSku] = []
    left_out: list[MerchantSku] = []
    for variant in product.variants:
        sku = variant.details.merchant_sku
        if sku is None or sku in skus or sku in left_out:
            continue
        if sku in others:
            left_out.append(sku)
            continue
        await classify(
            conn, merchant_id, sku, hs_code, actor, now, rng, decided_by=decision_id
        )
        skus.append(sku)
    return Classified(tuple(skus), tuple(left_out))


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
