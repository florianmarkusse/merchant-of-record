"""The monthly payout run (docs/design-payouts.md §3), under the merchant's lock:

    merchant_payout_run (local)
        ← merchant_payout_due, one per merchant and month
        ← merchant_payout_withdrawn, where the payout no longer fitted: the month again

It reads the balance, asks `mor.payouts.deciding`, and writes in one transaction what
the reserve gives back, the payout with its orders and entry, and the next month's fact.
Its row, unique per merchant, month and number, makes a second delivery do nothing. Time
starts it, or a payout withdrawn. Never commits.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from fractions import Fraction

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_all, fetch_one, one_value

from mor.audit import Actor, ActorKind
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    MarketLoadId,
    MerchantId,
    MerchantPayoutDestinationId,
    MerchantPayoutId,
    MerchantPayoutRunId,
    MerchantPayoutTermsId,
    ReserveHoldId,
    new_uuid7,
)
from mor.ledger.store import record_entry
from mor.markets.store import latest_load, read_fx_rates
from mor.merchants.records import KybState
from mor.messaging.facts import MerchantPayoutWithdrawnV1
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.approving import approval_needed, approve
from mor.payouts.balance import MerchantBalance, OrderOwed, merchant_balance
from mor.payouts.deciding import (
    PAID_ROUNDING,
    CarriedOver,
    CurrencyPayable,
    NothingDue,
    Part,
    Pays,
    RateMissing,
    ReserveUse,
    decide,
    rates_into,
)
from mor.payouts.entries import payout_entry, reserve_entry
from mor.payouts.records import Hold, PayoutState, RunState, WithdrawnReason
from mor.payouts.release import Held, Releasable
from mor.payouts.settings import (
    LockedPayee,
    destination_in_force,
    month_after,
    month_start,
    payout_currencies,
    payout_terms,
    schedule_run,
)


RUN_ACTOR = Actor(ActorKind.SYSTEM, ActorId("merchant_payout_run"))
RESERVE_HELD = timedelta(days=120)
LOOK_AGAIN = timedelta(days=1)  # for a rate


# --- what it reads -------------------------------------------------------------------


@dataclass(frozen=True)
class _RunRow:
    id: MerchantPayoutRunId
    number: int  # from 1 per month
    state: RunState


@dataclass(frozen=True, kw_only=True)
class _HoldRow:
    id: ReserveHoldId
    currency: Currency
    left_minor: int
    ends_at: datetime


async def holds_left(conn: Connection, merchant_id: MerchantId) -> tuple[Hold, ...]:
    """What the reserve still holds, the oldest month's first."""
    rows = await fetch_all(
        conn,
        """
        WITH held AS (
          SELECT h.id, h.currency, h.ends_at, r.month,
                 (h.amount_minor - coalesce(
                    (SELECT sum(u.amount_minor) FROM reserve_use u
                     WHERE u.hold_id = h.id), 0))::bigint AS left_minor
          FROM reserve_hold h
          JOIN merchant_payout p ON p.id = h.payout_id
          JOIN merchant_payout_run r ON r.id = p.run_id
          WHERE r.merchant_id = %(merchant)s
        )
        SELECT id, currency, left_minor, ends_at FROM held
        WHERE left_minor > 0
        ORDER BY month, currency, id
        """,
        {"merchant": merchant_id},
        _HoldRow,
    )
    holds: list[Hold] = []
    for row in rows:
        holds.append(Hold(row.id, Money(row.left_minor, row.currency), row.ends_at))
    return tuple(holds)


async def _carried_over(conn: Connection, merchant_id: MerchantId) -> int:
    """The months carried over since one that was paid or had nothing due. A month
    stopped by us, or whose payout did not arrive, counts neither way: the money waited,
    and not for being too little."""
    return await one_value(
        conn,
        """
        SELECT count(*) FROM merchant_payout_run r
        WHERE r.merchant_id = %(merchant)s AND r.state = 'carried_over'
          AND NOT EXISTS (SELECT 1 FROM merchant_payout_run later
                          LEFT JOIN merchant_payout p ON p.run_id = later.id
                          WHERE later.merchant_id = r.merchant_id
                            AND later.month > r.month
                            AND (later.state = 'nothing_due'
                                 OR p.state IN ('awaiting_approval', 'instructed',
                                                'paid')))
        """,
        {"merchant": merchant_id},
        int,
    )


@dataclass(frozen=True)
class _Rates:
    load_id: MarketLoadId | None
    into: dict[Currency, Fraction]


async def _rates(conn: Connection, paid_in: Currency, today: date) -> _Rates:
    load = await latest_load(conn)
    if load is None:
        return _Rates(None, rates_into((), paid_in, today))
    fx_rates = await read_fx_rates(conn, load.id)
    return _Rates(load.id, rates_into(fx_rates, paid_in, today))


def _released(balance: MerchantBalance) -> tuple[OrderOwed, ...]:
    released: list[OrderOwed] = []
    for order in balance.orders:
        match order.release:
            case Releasable():
                released.append(order)
            case Held():
                pass
    return tuple(released)


def _payable(
    balance: MerchantBalance, released: Sequence[OrderOwed]
) -> tuple[CurrencyPayable, ...]:
    payable: list[CurrencyPayable] = []
    for each in balance.currencies:
        added = 0
        for order in released:
            for amount in order.owed:
                if amount.currency == each.currency:
                    added += amount.amount_minor
        payable.append(CurrencyPayable(each.currency, each.payable_minor, added))
    return tuple(payable)


# --- what it writes ------------------------------------------------------------------


async def _write_run(
    conn: Connection,
    merchant_id: MerchantId,
    month: date,
    number: int,
    before: _RunRow | None,
    state: RunState,
    left: Money | None,
    now: datetime,
    rng: random.Random,
) -> MerchantPayoutRunId:
    """The run's row, which only one that waited has already."""
    left_minor = None if left is None else left.amount_minor
    left_currency = None if left is None else left.currency
    if before is not None:
        await conn.execute(
            """
            UPDATE merchant_payout_run
            SET state = %(state)s, left_minor = %(left_minor)s,
                left_currency = %(left_currency)s, updated_at = %(now)s
            WHERE id = %(id)s
            """,
            {
                "state": state,
                "left_minor": left_minor,
                "left_currency": left_currency,
                "now": now,
                "id": before.id,
            },
        )
        return before.id
    run_id = MerchantPayoutRunId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO merchant_payout_run
          (id, merchant_id, month, number, state, left_minor, left_currency,
           created_at, updated_at)
        VALUES (%(id)s, %(merchant)s, %(month)s, %(number)s, %(state)s,
                %(left_minor)s, %(left_currency)s, %(now)s, %(now)s)
        """,
        {
            "id": run_id,
            "merchant": merchant_id,
            "month": month,
            "number": number,
            "state": state,
            "left_minor": left_minor,
            "left_currency": left_currency,
            "now": now,
        },
    )
    return run_id


async def _write_uses(
    conn: Connection,
    run_id: MerchantPayoutRunId,
    merchant_id: MerchantId,
    uses: Sequence[ReserveUse],
    now: datetime,
    rng: random.Random,
) -> None:
    if not uses:
        return
    for use in uses:
        await conn.execute(
            """
            INSERT INTO reserve_use (hold_id, run_id, reason, amount_minor)
            VALUES (%(hold)s, %(run)s, %(reason)s, %(amount)s)
            """,
            {
                "hold": use.hold_id,
                "run": run_id,
                "reason": use.reason,
                "amount": use.amount.amount_minor,
            },
        )
    await record_entry(
        conn, reserve_entry(run_id, merchant_id, uses, RUN_ACTOR, now, rng)
    )


async def _write_part(
    conn: Connection,
    payout_id: MerchantPayoutId,
    part: Part,
    paid_in: Currency,
    load_id: MarketLoadId | None,
    now: datetime,
    rng: random.Random,
) -> None:
    converts = part.currency != paid_in
    # Another currency's rate came from a load.
    assert load_id is not None or not converts, payout_id
    await conn.execute(
        """
        INSERT INTO merchant_payout_part
          (payout_id, currency, payable_minor, reserve_minor, paid_minor,
           rate_numerator, rate_denominator, market_load_id, rounding)
        VALUES (%(payout)s, %(currency)s, %(payable)s, %(reserve)s, %(paid)s,
                %(numerator)s, %(denominator)s, %(load)s, %(rounding)s)
        """,
        {
            "payout": payout_id,
            "currency": part.currency,
            "payable": part.payable_minor,
            "reserve": part.reserve_minor,
            "paid": part.paid_minor,
            "numerator": part.rate.numerator if converts else None,
            "denominator": part.rate.denominator if converts else None,
            "load": load_id if converts else None,
            "rounding": PAID_ROUNDING if converts else None,
        },
    )
    if part.reserve_minor == 0:
        return
    await conn.execute(
        """
        INSERT INTO reserve_hold (id, payout_id, currency, amount_minor, ends_at)
        VALUES (%(id)s, %(payout)s, %(currency)s, %(amount)s, %(ends_at)s)
        """,
        {
            "id": ReserveHoldId(new_uuid7(now, rng)),
            "payout": payout_id,
            "currency": part.currency,
            "amount": part.reserve_minor,
            "ends_at": now + RESERVE_HELD,
        },
    )


async def _write_order(
    conn: Connection, payout_id: MerchantPayoutId, order: OrderOwed
) -> None:
    """Its primary key refuses an order that a payout took before."""
    await conn.execute(
        "INSERT INTO merchant_payout_order (order_id, payout_id)"
        " VALUES (%(order)s, %(payout)s)",
        {"order": order.order_id, "payout": payout_id},
    )
    for amount in order.owed:
        await conn.execute(
            """
            INSERT INTO merchant_payout_order_amount (order_id, currency, amount_minor)
            VALUES (%(order)s, %(currency)s, %(amount)s)
            """,
            {
                "order": order.order_id,
                "currency": amount.currency,
                "amount": amount.amount_minor,
            },
        )


async def _write_payout(
    conn: Connection,
    run_id: MerchantPayoutRunId,
    merchant_id: MerchantId,
    terms_id: MerchantPayoutTermsId,
    destination_id: MerchantPayoutDestinationId,
    pays: Pays,
    released: Sequence[OrderOwed],
    load_id: MarketLoadId | None,
    now: datetime,
    rng: random.Random,
) -> MerchantPayoutId:
    payout_id = MerchantPayoutId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO merchant_payout
          (id, run_id, terms_id, destination_id, state, amount_minor,
           transfer_fee_minor, currency, created_at, updated_at)
        VALUES (%(id)s, %(run)s, %(terms)s, %(destination)s, %(state)s, %(amount)s,
                %(fee)s, %(currency)s, %(now)s, %(now)s)
        """,
        {
            "id": payout_id,
            "run": run_id,
            "terms": terms_id,
            "destination": destination_id,
            "state": PayoutState.AWAITING_APPROVAL,
            "amount": pays.amount.amount_minor,
            "fee": pays.transfer_fee.amount_minor,
            "currency": pays.amount.currency,
            "now": now,
        },
    )
    for part in pays.parts:
        await _write_part(
            conn, payout_id, part, pays.amount.currency, load_id, now, rng
        )
    for order in released:
        await _write_order(conn, payout_id, order)
    await record_entry(
        conn, payout_entry(run_id, merchant_id, pays, RUN_ACTOR, now, rng)
    )
    return payout_id


# --- the consumer --------------------------------------------------------------------


async def _finish(
    conn: Connection,
    merchant_id: MerchantId,
    month: date,
    number: int,
    before: _RunRow | None,
    state: RunState,
    left: Money | None,
    uses: Sequence[ReserveUse],
    now: datetime,
    rng: random.Random,
) -> MerchantPayoutRunId:
    """The run is over. The month's first schedules the next month only now, so one that
    waits for a rate is never overtaken."""
    run_id = await _write_run(
        conn, merchant_id, month, number, before, state, left, now, rng
    )
    await _write_uses(conn, run_id, merchant_id, uses, now, rng)
    if number > 1:
        return run_id
    following = month_after(month)
    await schedule_run(
        conn, merchant_id, following, month_start(following), RUN_ACTOR, now, rng
    )
    return run_id


async def _last_run(
    conn: Connection, merchant_id: MerchantId, month: date
) -> _RunRow | None:
    return await fetch_one(
        conn,
        "SELECT id, number, state FROM merchant_payout_run"
        " WHERE merchant_id = %(merchant)s AND month = %(month)s"
        " ORDER BY number DESC LIMIT 1",
        {"merchant": merchant_id, "month": month},
        _RunRow,
    )


async def run_month(
    conn: Connection,
    payee: LockedPayee,
    month: date,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `merchant_payout_run`: the month's first run, or the one that waits."""
    before = await _last_run(conn, payee.merchant_id, month)
    if before is None:
        return await _run(conn, payee, month, 1, None, now, rng)
    if before.state != RunState.WAITING_FOR_RATE:
        return Stale()
    return await _run(conn, payee, month, before.number, before, now, rng)


async def run_again(
    conn: Connection,
    payee: LockedPayee,
    withdrawn: MerchantPayoutWithdrawnV1,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `merchant_payout_run`: the month once more, at today's balance, after a
    payout that no longer fitted. What a person refused waits for the next month."""
    match withdrawn.reason:
        case WithdrawnReason.REFUSED:
            return Stale()
        case WithdrawnReason.BALANCE_CHANGED | WithdrawnReason.CURRENCY_CHANGED:
            pass
    last = await _last_run(conn, payee.merchant_id, withdrawn.month)
    assert last is not None, "the withdrawn payout's own"
    if last.number != withdrawn.run_number:
        return Stale()
    number = last.number + 1
    return await _run(conn, payee, withdrawn.month, number, None, now, rng)


async def _run(
    conn: Connection,
    payee: LockedPayee,
    month: date,
    number: int,
    before: _RunRow | None,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    merchant_id = payee.merchant_id
    if payee.kyb_state != KybState.APPROVED:
        stopped = RunState.NOT_APPROVED
        await _finish(
            conn, merchant_id, month, number, before, stopped, None, (), now, rng
        )
        return Applied()
    terms = await payout_terms(conn, merchant_id)
    if terms is None:
        stopped = RunState.NO_TERMS
        await _finish(
            conn, merchant_id, month, number, before, stopped, None, (), now, rng
        )
        return Applied()
    destination = await destination_in_force(conn, merchant_id)
    assert destination is not None, "the merchant's first one started its runs"
    paid_in = (await payout_currencies(conn))[destination.currency]
    balance = await merchant_balance(conn, merchant_id, now)
    released = _released(balance)
    rates = await _rates(conn, destination.currency, now.date())
    decision = decide(
        _payable(balance, released),
        await holds_left(conn, merchant_id),
        terms.reserve_bps,
        paid_in,
        rates.into,
        await _carried_over(conn, merchant_id),
        now,
    )
    match decision:
        case RateMissing():
            waiting = RunState.WAITING_FOR_RATE
            if before is None:
                await _write_run(
                    conn, merchant_id, month, number, None, waiting, None, now, rng
                )
            await schedule_run(
                conn, merchant_id, month, now + LOOK_AGAIN, RUN_ACTOR, now, rng
            )
        case NothingDue(uses=uses):
            over = RunState.NOTHING_DUE
            await _finish(
                conn, merchant_id, month, number, before, over, None, uses, now, rng
            )
        case CarriedOver(uses=uses, left=left):
            over = RunState.CARRIED_OVER
            await _finish(
                conn, merchant_id, month, number, before, over, left, uses, now, rng
            )
        case Pays(uses=uses):
            over = RunState.PAYOUT_MADE
            run_id = await _finish(
                conn, merchant_id, month, number, before, over, None, uses, now, rng
            )
            payout_id = await _write_payout(
                conn,
                run_id,
                merchant_id,
                terms.id,
                destination.id,
                decision,
                released,
                rates.load_id,
                now,
                rng,
            )
            match approval_needed():
                case "by_person":
                    pass
                case "automatic":
                    await approve(
                        conn, payee, payout_id, destination.number, RUN_ACTOR, now, rng
                    )
    return Applied()
