"""What staff see of a merchant's payout runs. Only reads."""

from dataclasses import dataclass
from datetime import date, datetime

from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection
from mor.ids import MerchantId, MerchantPayoutRunId
from mor.money.currency import Currency
from mor.payouts.records import RunState


@dataclass(frozen=True, kw_only=True)
class RunSeen:
    id: MerchantPayoutRunId
    month: date
    state: RunState
    updated_at: datetime
    left_minor: int | None  # of one carried over
    paid_minor: int | None  # of one that made a payout
    transfer_fee_minor: int | None
    currency: Currency | None  # of either
    orders: int


async def recent_runs(
    conn: Connection, merchant_id: MerchantId, limit: int
) -> list[RunSeen]:
    """The latest month first."""
    return await fetch_all(
        conn,
        """
        SELECT r.id, r.month, r.state, r.updated_at, r.left_minor,
               p.amount_minor AS paid_minor, p.transfer_fee_minor,
               coalesce(p.currency, r.left_currency) AS currency,
               (SELECT count(*) FROM merchant_payout_order o
                WHERE o.payout_id = p.id) AS orders
        FROM merchant_payout_run r
        LEFT JOIN merchant_payout p ON p.run_id = r.id
        WHERE r.merchant_id = %(merchant)s
        ORDER BY r.month DESC, r.id
        LIMIT %(limit)s
        """,
        {"merchant": merchant_id, "limit": limit},
        RunSeen,
    )
