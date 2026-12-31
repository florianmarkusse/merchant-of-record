"""Suggested codes (docs/design-storefront.md §4). A suggestion is a row of its own,
never the classification: a person confirms or corrects it, and a new source is one
more writer here. Never commits."""

import random
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, fetch_one

from mor.catalog.records import SuggestionSource, Variant
from mor.catalog.store import lock_product
from mor.db.connect import Connection
from mor.ids import (
    ClassificationSuggestionId,
    HsCode,
    MerchantId,
    ProductId,
    new_uuid7,
)


# How `code_the_merchant_gives` reads the codes: a change to it is a new version.
MERCHANT_CODE_VERSION = 1
MIN_CODE_DIGITS = 6  # what our own code has at least


@dataclass(frozen=True, kw_only=True)
class Suggestion:
    id: ClassificationSuggestionId
    product_id: ProductId
    source: SuggestionSource
    source_version: int
    hs_code: HsCode | None  # None: the source has none now
    sureness_percent: int | None  # None: the source does not say
    created_at: datetime


def merchant_codes(variants: tuple[Variant, ...]) -> tuple[HsCode, ...]:
    """The different codes they carry, in order."""
    codes: set[HsCode] = set()
    for variant in variants:
        if variant.details.merchant_hs_code is not None:
            codes.add(variant.details.merchant_hs_code)
    return tuple(sorted(codes))


def code_the_merchant_gives(variants: tuple[Variant, ...]) -> HsCode | None:
    """The one code a product's variants agree on, if it is long enough to be ours."""
    codes = merchant_codes(variants)
    if len(codes) != 1 or len(codes[0]) < MIN_CODE_DIGITS:
        return None
    return codes[0]


async def suggest_merchant_code(
    conn: Connection,
    product_id: ProductId,
    variants: tuple[Variant, ...],
    now: datetime,
    rng: random.Random,
) -> None:
    """What the merchant's own code says now, as a new row only when it says
    something else than before. The next number is taken under the product's lock."""
    known = await lock_product(conn, product_id)
    assert known, "the caller made it, or holds its lock"
    source = SuggestionSource.MERCHANT_CODE
    hs_code = code_the_merchant_gives(variants)
    last = await fetch_one(
        conn,
        """
        SELECT number, source_version, hs_code FROM classification_suggestion
        WHERE product_id = %(product)s AND source = %(source)s
        ORDER BY number DESC LIMIT 1
        """,
        {"product": product_id, "source": source},
        _Last,
    )
    if last is None and hs_code is None:
        return
    if last is not None:
        if last.hs_code == hs_code and last.source_version == MERCHANT_CODE_VERSION:
            return
    await conn.execute(
        """
        INSERT INTO classification_suggestion
          (id, product_id, source, number, source_version, hs_code,
           sureness_percent, created_at)
        VALUES
          (%(id)s, %(product)s, %(source)s, %(number)s, %(version)s, %(hs_code)s,
           NULL, %(now)s)
        """,
        {
            "id": ClassificationSuggestionId(new_uuid7(now, rng)),
            "product": product_id,
            "source": source,
            "number": 1 if last is None else last.number + 1,
            "version": MERCHANT_CODE_VERSION,
            "hs_code": hs_code,
            "now": now,
        },
    )


@dataclass(frozen=True)
class _Last:
    number: int
    source_version: int
    hs_code: HsCode | None


async def suggestions_in_force(
    conn: Connection, merchant_id: MerchantId
) -> dict[ProductId, list[Suggestion]]:
    """What each source says now of each of the merchant's products; a source that
    has no code for one is left out."""
    rows = await fetch_all(
        conn,
        """
        SELECT DISTINCT ON (s.product_id, s.source)
               s.id, s.product_id, s.source, s.source_version, s.hs_code,
               s.sureness_percent, s.created_at
        FROM classification_suggestion s
        JOIN product p ON p.id = s.product_id
        WHERE p.merchant_id = %(merchant)s
        ORDER BY s.product_id, s.source, s.number DESC
        """,
        {"merchant": merchant_id},
        Suggestion,
    )
    in_force: dict[ProductId, list[Suggestion]] = {}
    for suggestion in rows:
        if suggestion.hs_code is not None:
            in_force.setdefault(suggestion.product_id, []).append(suggestion)
    return in_force
