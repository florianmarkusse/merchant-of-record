"""An approved payout's way to its money in the database, and its conversions
(docs/design-payouts.md §7). `settle_conversion` is the one place a conversion's state
changes, booking its money and saying that it ended. Every function runs under the
payout's lock, in the caller's transaction, and never commits."""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from postgresql_kit.rows import fetch_all, fetch_one, one_row, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    MarketLoadId,
    MerchantId,
    PayoutConversionId,
    RailAccountId,
    RailIdempotencyKey,
    new_uuid7,
)
from mor.ledger.store import record_entry
from mor.messaging.facts import (
    PayoutConversionEndedV1,
    PayoutConversionWantedV1,
    RailMovementNamedV1,
)
from mor.messaging.guard import VendorRequestState
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.buying import Buys, RefusedAsk, worth_at_reference
from mor.payouts.entries import conversion_entry
from mor.payouts.records import ConversionState, FundingWait, PayoutRail
from mor.payouts.store import LockedPayout
from mor.rails.port import ConversionStatus, RailConversion


# --- the payout's own row -------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class PayoutFunding:
    rail_account_id: RailAccountId  # the rail in force when it was approved
    most_per_transfer_minor: int | None
    round: int  # goes up each time it has to wait
    waits_for: FundingWait | None


async def start_funding(
    conn: Connection, payout: LockedPayout, rail: PayoutRail, now: datetime
) -> None:
    most = rail.most_per_transfer
    await conn.execute(
        """
        INSERT INTO merchant_payout_funding
          (payout_id, rail_account_id, most_per_transfer_minor, round, waits_for,
           created_at, updated_at)
        VALUES (%(payout)s, %(rail)s, %(most)s, 1, NULL, %(now)s, %(now)s)
        """,
        {
            "payout": payout.id,
            "rail": rail.account_id,
            "most": None if most is None else most.amount_minor,
            "now": now,
        },
    )


async def funding_of(conn: Connection, payout: LockedPayout) -> PayoutFunding:
    """Of a payout that was approved."""
    return await one_row(
        conn,
        "SELECT rail_account_id, most_per_transfer_minor, round, waits_for"
        " FROM merchant_payout_funding WHERE payout_id = %(payout)s",
        {"payout": payout.id},
        PayoutFunding,
    )


async def set_wait(
    conn: Connection,
    payout: LockedPayout,
    funding: PayoutFunding,
    wait: FundingWait | None,
    now: datetime,
) -> int:
    """Its round from now on: the next one, where it has to wait."""
    number = funding.round if wait is None else funding.round + 1
    await conn.execute(
        "UPDATE merchant_payout_funding"
        " SET waits_for = %(wait)s, round = %(round)s, updated_at = %(now)s"
        " WHERE payout_id = %(payout)s",
        {"wait": wait, "round": number, "now": now, "payout": payout.id},
    )
    return number


# --- its conversions ------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Conversion:
    """Read under the payout's lock."""

    id: PayoutConversionId
    round: int
    rail_account_id: RailAccountId
    idempotency_key: RailIdempotencyKey
    sell_currency: Currency
    buy_currency: Currency
    asked_minor: int
    asked_currency: Currency
    reference_numerator: int
    reference_denominator: int
    request_state: VendorRequestState
    state: ConversionState


async def conversions_of(conn: Connection, payout: LockedPayout) -> list[Conversion]:
    return await fetch_all(
        conn,
        """
        SELECT id, round, rail_account_id, idempotency_key, sell_currency,
               buy_currency, asked_minor, asked_currency, reference_numerator,
               reference_denominator, request_state, state
        FROM payout_conversion WHERE payout_id = %(payout)s ORDER BY number
        """,
        {"payout": payout.id},
        Conversion,
    )


async def conversion_of(
    conn: Connection, payout: LockedPayout, conversion_id: PayoutConversionId
) -> Conversion:
    for conversion in await conversions_of(conn, payout):
        if conversion.id == conversion_id:
            return conversion
    raise AssertionError(f"payout {payout.id} has no conversion {conversion_id}")


def is_open(state: ConversionState) -> bool:
    """The payout does nothing more until it ended."""
    match state:
        case (
            ConversionState.REQUESTED
            | ConversionState.BOOKED
            | ConversionState.NEEDS_PERSON
        ):
            return True
        case (
            ConversionState.SETTLED | ConversionState.REFUSED | ConversionState.GIVEN_UP
        ):
            return False


def can_look_for(state: ConversionState) -> bool:
    """Whether a person may have the rail asked for it once more: one in doubt, and one
    given up, as the rail may have made it after all. The others are asked for by their
    own facts, or ended as the rail said."""
    match state:
        case ConversionState.NEEDS_PERSON | ConversionState.GIVEN_UP:
            return True
        case (
            ConversionState.REQUESTED
            | ConversionState.BOOKED
            | ConversionState.SETTLED
            | ConversionState.REFUSED
        ):
            return False


def refused_in(conversions: Sequence[Conversion], number: int) -> frozenset[RefusedAsk]:
    """`number`: the round."""
    refused: set[RefusedAsk] = set()
    for each in conversions:
        if each.round == number and each.state == ConversionState.REFUSED:
            refused.add(RefusedAsk(each.sell_currency, each.asked_currency))
    return frozenset(refused)


async def _write_step(
    conn: Connection,
    conversion_id: PayoutConversionId,
    state: ConversionState,
    detail: str | None,
    actor: Actor,
    now: datetime,
) -> None:
    before = await one_value(
        conn,
        "SELECT count(*) FROM payout_conversion_step"
        " WHERE conversion_id = %(conversion)s",
        {"conversion": conversion_id},
        int,
    )
    await conn.execute(
        """
        INSERT INTO payout_conversion_step
          (conversion_id, number, state, detail, recorded_at, actor_kind, actor_id)
        VALUES (%(conversion)s, %(number)s, %(state)s, %(detail)s, %(now)s,
                %(actor_kind)s, %(actor_id)s)
        """,
        {
            "conversion": conversion_id,
            "number": before + 1,
            "state": state,
            "detail": detail,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )


async def insert_conversion(
    conn: Connection,
    payout: LockedPayout,
    funding: PayoutFunding,
    number: int,
    buys: Buys,
    load_id: MarketLoadId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    conversion_id = PayoutConversionId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO payout_conversion
          (id, payout_id, number, round, rail_account_id, idempotency_key,
           sell_currency, buy_currency, asked_minor, asked_currency,
           reference_numerator, reference_denominator, market_load_id, request_state,
           sends, state, created_at, updated_at)
        VALUES (%(id)s, %(payout)s, %(number)s, %(round)s, %(rail)s, %(key)s, %(sell)s,
                %(buy)s, %(asked)s, %(asked_currency)s, %(numerator)s, %(denominator)s,
                %(load)s, %(request_state)s, 0, %(state)s, %(now)s, %(now)s)
        """,
        {
            "id": conversion_id,
            "payout": payout.id,
            "number": number,
            "round": funding.round,
            "rail": funding.rail_account_id,
            "key": RailIdempotencyKey(f"payout-conversion:{payout.id}:{number}"),
            "sell": buys.sell,
            "buy": buys.buy,
            "asked": buys.asked.amount_minor,
            "asked_currency": buys.asked.currency,
            "numerator": buys.reference.numerator,
            "denominator": buys.reference.denominator,
            "load": load_id,
            "request_state": VendorRequestState.NOT_SENT,
            "state": ConversionState.REQUESTED,
            "now": now,
        },
    )
    await _write_step(conn, conversion_id, ConversionState.REQUESTED, None, actor, now)
    wanted = PayoutConversionWantedV1(payout_id=payout.id, conversion_id=conversion_id)
    await append_fact(conn, wanted, actor, now, rng)


async def settle_conversion(
    conn: Connection,
    payout: LockedPayout,
    conversion: Conversion,
    state: ConversionState,
    detail: str | None,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """Its new state. The same state again only records why. Once it ended, the payout
    looks at the account again."""
    await _write_step(conn, conversion.id, state, detail, actor, now)
    if state == conversion.state:
        return
    await conn.execute(
        "UPDATE payout_conversion SET state = %(state)s, updated_at = %(now)s"
        " WHERE id = %(id)s",
        {"state": state, "now": now, "id": conversion.id},
    )
    if not is_open(state):
        ended = PayoutConversionEndedV1(
            payout_id=payout.id, conversion_id=conversion.id
        )
        await append_fact(conn, ended, actor, now, rng)


async def book_conversion(
    conn: Connection,
    payout: LockedPayout,
    conversion: Conversion,
    made: RailConversion,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The rail made it: what it sold and bought, at which rate, and its entry."""
    state = ConversionState.BOOKED
    match made.status:
        case ConversionStatus.PENDING:
            pass
        case ConversionStatus.SETTLED:
            state = ConversionState.SETTLED
    # In one statement: a CHECK holds the amounts to the state.
    await conn.execute(
        """
        UPDATE payout_conversion
        SET state = %(state)s, updated_at = %(now)s,
            provider_conversion_id = %(theirs)s, sold_minor = %(sold)s,
            bought_minor = %(bought)s, rate_numerator = %(numerator)s,
            rate_denominator = %(denominator)s, converted_at = %(converted_at)s
        WHERE id = %(id)s
        """,
        {
            "state": state,
            "now": now,
            "theirs": made.provider_conversion_id,
            "sold": made.sold.amount_minor,
            "bought": made.bought.amount_minor,
            "numerator": made.rate.numerator,
            "denominator": made.rate.denominator,
            "converted_at": made.converted_at,
            "id": conversion.id,
        },
    )
    await _write_step(conn, conversion.id, state, None, actor, now)
    for currency in (conversion.sell_currency, conversion.buy_currency):
        named = RailMovementNamedV1(
            rail_account_id=conversion.rail_account_id, currency=currency
        )
        await append_fact(conn, named, actor, now, rng)
    reference = Fraction(
        conversion.reference_numerator, conversion.reference_denominator
    )
    await record_entry(
        conn,
        conversion_entry(
            payout.run_id,
            conversion.id,
            conversion.rail_account_id,
            made.sold,
            made.bought,
            worth_at_reference(made.bought, conversion.sell_currency, reference),
            made.converted_at,
            actor,
            now,
            rng,
        ),
    )
    if not is_open(state):
        ended = PayoutConversionEndedV1(
            payout_id=payout.id, conversion_id=conversion.id
        )
        await append_fact(conn, ended, actor, now, rng)


# --- what else counts on the account --------------------------------------------------


async def promised(
    conn: Connection, account_id: RailAccountId, payout: LockedPayout
) -> list[Money]:
    """What the account may still show and other payouts count on: transfers the rail
    has not said it took, and what was bought for a payout that is not sent yet."""
    return await fetch_all(
        conn,
        """
        WITH counted_on AS (
          SELECT i.currency, i.amount_minor
          FROM payout_instruction i
          WHERE i.rail_account_id = %(account)s
            AND i.state IN ('requested', 'needs_person')
            AND i.request_state IN ('not_sent', 'sent')
          UNION ALL
          SELECT c.buy_currency AS currency, c.bought_minor AS amount_minor
          FROM payout_conversion c JOIN merchant_payout p ON p.id = c.payout_id
          WHERE c.rail_account_id = %(account)s AND c.payout_id <> %(payout)s
            AND c.state IN ('booked', 'settled') AND p.state = 'funding'
        )
        SELECT sum(o.amount_minor)::bigint AS amount_minor, o.currency
        FROM counted_on o GROUP BY o.currency ORDER BY o.currency
        """,
        {"account": account_id, "payout": payout.id},
        Money,
    )


@dataclass(frozen=True)
class _Pair:
    sell_currency: Currency
    buy_currency: Currency


async def unsure_currencies(
    conn: Connection, account_id: RailAccountId, payout: LockedPayout
) -> frozenset[Currency]:
    """Of another payout's conversion there that nobody knows was made: a unique index
    allows one."""
    pair = await fetch_one(
        conn,
        """
        SELECT sell_currency, buy_currency FROM payout_conversion
        WHERE rail_account_id = %(account)s AND payout_id <> %(payout)s
          AND state IN ('requested', 'needs_person')
        """,
        {"account": account_id, "payout": payout.id},
        _Pair,
    )
    if pair is None:
        return frozenset()
    return frozenset((pair.sell_currency, pair.buy_currency))


async def conversion_fees_left(
    conn: Connection, merchant_id: MerchantId
) -> list[Money]:
    """Per currency, what is left of the conversion fees buyers paid on the orders its
    payouts released, less what its runs cleared. Below zero once a refund after that
    gave one back."""
    return await fetch_all(
        conn,
        """
        WITH moved AS (
          SELECT l.currency, l.amount_minor
          FROM merchant_payout_run r
          JOIN merchant_payout p ON p.run_id = r.id
          JOIN merchant_payout_order o ON o.payout_id = p.id
          JOIN journal_entry e ON e.order_id = o.order_id
          JOIN journal_line l ON l.entry_id = e.id
          WHERE r.merchant_id = %(merchant)s AND l.account_kind = 'fx_fee_collected'
          UNION ALL
          SELECT l.currency, l.amount_minor
          FROM merchant_payout_run r
          JOIN journal_entry e ON e.payout_run_id = r.id
          JOIN journal_line l ON l.entry_id = e.id
          WHERE r.merchant_id = %(merchant)s AND l.account_kind = 'fx_fee_collected'
        )
        SELECT -sum(m.amount_minor)::bigint AS amount_minor, m.currency
        FROM moved m GROUP BY m.currency HAVING sum(m.amount_minor) <> 0
        ORDER BY m.currency
        """,
        {"merchant": merchant_id},
        Money,
    )
