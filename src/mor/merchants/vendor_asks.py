"""The daily cap on new vendor lookups a merchant's estimates, or its storefront, start
(decided 19-Nov-2026, docs/design-quote.md §5, 4d-1): vendors bill per call,
so what costs money is counted, not requests. The count is a row per
merchant, source and UTC day, read and raised under its lock in the estimate's
transaction; the day is a business rule compared under that lock."""

from datetime import date

from postgresql_kit.rows import one_value

from mor.db.connect import Connection
from mor.ids import MerchantId
from mor.merchants.records import VendorAskSource


async def take_vendor_asks(
    conn: Connection,
    merchant_id: MerchantId,
    source: VendorAskSource,
    day: date,
    count: int,
    limit: int,
) -> bool:
    """Count `count` new lookups against the merchant's day, if that stays
    within `limit`; False, and nothing counted, if it would not. Never
    commits."""
    assert count > 0
    await conn.execute(
        """
        INSERT INTO merchant_vendor_asks (merchant_id, day, source, asks)
        VALUES (%(merchant)s, %(day)s, %(source)s, 0)
        ON CONFLICT (merchant_id, day, source) DO NOTHING
        """,
        {"merchant": merchant_id, "day": day, "source": source},
    )
    asks = await one_value(
        conn,
        """
        SELECT asks FROM merchant_vendor_asks
        WHERE merchant_id = %(merchant)s AND day = %(day)s AND source = %(source)s
        FOR UPDATE
        """,
        {"merchant": merchant_id, "day": day, "source": source},
        int,
    )
    if asks + count > limit:
        return False
    await conn.execute(
        """
        UPDATE merchant_vendor_asks SET asks = asks + %(count)s
        WHERE merchant_id = %(merchant)s AND day = %(day)s AND source = %(source)s
        """,
        {"count": count, "merchant": merchant_id, "day": day, "source": source},
    )
    return True
