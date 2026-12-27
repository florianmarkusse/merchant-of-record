"""Our reference rates into the currency a merchant is paid in, from the market data in
force (docs/design-payouts.md §3). Only reads."""

from dataclasses import dataclass
from datetime import date
from fractions import Fraction

from mor.db.connect import Connection
from mor.ids import MarketLoadId
from mor.markets.store import latest_load, read_fx_rates
from mor.money.currency import Currency
from mor.payouts.deciding import rates_into


@dataclass(frozen=True)
class ReferenceRates:
    """`into`: units of the currency paid in per unit of each. One too old is absent."""

    load_id: MarketLoadId | None
    into: dict[Currency, Fraction]


async def reference_rates(
    conn: Connection, paid_in: Currency, today: date
) -> ReferenceRates:
    load = await latest_load(conn)
    if load is None:
        return ReferenceRates(None, rates_into((), paid_in, today))
    fx_rates = await read_fx_rates(conn, load.id)
    return ReferenceRates(load.id, rates_into(fx_rates, paid_in, today))
