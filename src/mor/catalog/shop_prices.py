"""How the prices of a merchant's shop are read (docs/design-storefront.md §4). A shop
whose prices include tax has its merchant say whether that is its price without tax all
the same, or which rate to take out. Until then its products have no price of ours.

An answer is given for the setting as the merchant saw it, by its number: one that the
shop changed since, or changed back, asks anew. Persistence functions take the
connection first and never commit."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from postgresql_kit.rows import fetch_all, maybe_value, one_row, one_value

from mor.audit import Actor
from mor.catalog.entering import LockedEntry
from mor.catalog.records import PriceReading
from mor.db.connect import Connection
from mor.ids import MerchantId, ShopConnectionId
from mor.merchants.store import lock_merchant
from mor.money.amount import Money
from mor.money.rounding import RoundingMode, round_fraction


@dataclass(frozen=True)
class AsListed:
    """The listed price is the merchant's price without tax."""


@dataclass(frozen=True)
class TaxTakenOut:
    rate: Fraction  # 1/10 for 10%

    def __post_init__(self) -> None:
        if not 0 < self.rate < 1:
            raise ValueError(f"no tax rate: {self.rate}")


type TaxAnswer = AsListed | TaxTakenOut


@dataclass(frozen=True, kw_only=True)
class ShopPrices:
    include_tax: bool | None  # None: not read yet
    setting_number: int  # what an answer is given for
    answer: TaxAnswer | None  # in force; None too where there is nothing to answer


def price_without_tax(listed: Money, shop: ShopPrices) -> Money | None:
    """The merchant's price from the one its shop lists; None before we know how. What
    rounding adds or takes is in no books: the merchant names its price this way."""
    match shop.include_tax:
        case None:
            return None
        case False:
            return listed
        case True:
            pass
    match shop.answer:
        case None:
            return None
        case AsListed():
            return listed
        case TaxTakenOut(rate=rate):
            # No price is below zero, so away from zero is up.
            mode = RoundingMode.HALF_AWAY_FROM_ZERO
            return Money(
                round_fraction(listed.amount_minor / (1 + rate), mode),
                listed.currency,
            )


@dataclass(frozen=True, kw_only=True)
class _PricesRow:
    connection_id: ShopConnectionId
    include_tax: bool | None
    setting_number: int
    reading: PriceReading | None
    rate_numerator: int | None
    rate_denominator: int | None


def _answer_of(row: _PricesRow) -> TaxAnswer | None:
    match row.reading:
        case None:
            return None
        case PriceReading.AS_LISTED:
            return AsListed()
        case PriceReading.TAX_TAKEN_OUT:
            assert row.rate_numerator is not None  # the table's CHECK
            assert row.rate_denominator is not None
            return TaxTakenOut(Fraction(row.rate_numerator, row.rate_denominator))


async def shop_prices_of(
    conn: Connection, merchant_id: MerchantId
) -> dict[ShopConnectionId, ShopPrices]:
    """For each shop of the merchant."""
    rows = await fetch_all(
        conn,
        """
        SELECT DISTINCT ON (c.id)
               c.id AS connection_id, c.prices_include_tax AS include_tax,
               c.tax_setting_number AS setting_number, a.reading, a.rate_numerator,
               a.rate_denominator
        FROM shop_connection c
        LEFT JOIN shop_price_answer a ON a.connection_id = c.id
          AND a.tax_setting_number = c.tax_setting_number AND c.prices_include_tax
        WHERE c.merchant_id = %(merchant)s
        ORDER BY c.id, a.number DESC
        """,
        {"merchant": merchant_id},
        _PricesRow,
    )
    found: dict[ShopConnectionId, ShopPrices] = {}
    for row in rows:
        found[row.connection_id] = ShopPrices(
            include_tax=row.include_tax,
            setting_number=row.setting_number,
            answer=_answer_of(row),
        )
    return found


async def record_tax_setting(
    conn: Connection, connection_id: ShopConnectionId, include_tax: bool
) -> None:
    """What the shop says now, under the connection's row lock. A change takes the
    merchant's too, as it bears on what may be sold."""
    changed_of = await maybe_value(
        conn,
        """
        SELECT merchant_id FROM shop_connection
        WHERE id = %(connection)s
          AND prices_include_tax IS DISTINCT FROM %(include_tax)s
        """,
        {"include_tax": include_tax, "connection": connection_id},
        uuid.UUID,
    )
    if changed_of is None:
        return
    await lock_merchant(conn, MerchantId(changed_of))
    await conn.execute(
        """
        UPDATE shop_connection
        SET prices_include_tax = %(include_tax)s,
            tax_setting_number = tax_setting_number + 1
        WHERE id = %(connection)s
        """,
        {"include_tax": include_tax, "connection": connection_id},
    )


@dataclass(frozen=True)
class Answered:
    """In force from now."""


@dataclass(frozen=True)
class SettingChanged:
    """The shop's setting is not the one the merchant was shown."""


@dataclass(frozen=True)
class _SettingRow:
    include_tax: bool | None
    setting_number: int


async def answer_prices(
    conn: Connection,
    entry: LockedEntry,
    connection_id: ShopConnectionId,
    setting_number: int,
    answer: TaxAnswer,
    actor: Actor,
    now: datetime,
) -> Answered | SettingChanged:
    """`setting_number`: of the setting that the merchant was asked about. The entry's
    locks keep the setting and number the answers. `connection_id` is the shop that the
    entry was locked by."""
    asked = await one_row(
        conn,
        """
        SELECT prices_include_tax AS include_tax, tax_setting_number AS setting_number
        FROM shop_connection
        WHERE id = %(connection)s AND merchant_id = %(merchant)s
        """,
        {"connection": connection_id, "merchant": entry.merchant_id},
        _SettingRow,
    )
    if asked.include_tax is not True or asked.setting_number != setting_number:
        return SettingChanged()
    match answer:
        case AsListed():
            reading, rate = PriceReading.AS_LISTED, None
        case TaxTakenOut(rate=named):
            reading, rate = PriceReading.TAX_TAKEN_OUT, named
    number = await one_value(
        conn,
        """
        SELECT coalesce(max(number), 0) + 1 AS number FROM shop_price_answer
        WHERE connection_id = %(connection)s
        """,
        {"connection": connection_id},
        int,
    )
    await conn.execute(
        """
        INSERT INTO shop_price_answer
          (connection_id, number, tax_setting_number, reading, rate_numerator,
           rate_denominator, created_at, actor_kind, actor_id)
        VALUES
          (%(connection)s, %(number)s, %(setting)s, %(reading)s, %(numerator)s,
           %(denominator)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "connection": connection_id,
            "number": number,
            "setting": setting_number,
            "reading": reading,
            "numerator": None if rate is None else rate.numerator,
            "denominator": None if rate is None else rate.denominator,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    return Answered()
