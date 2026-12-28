"""Owing a buyer money back (docs/design-refunds.md §3 to §5):

    request_refund          of an order's units, under the order's lock
    units_left              of an order, for a refund of all of them
    refund_cancelled        (local) of all that is left of a cancelled order
    refund_unsent           of an order that waited for its merchant and is not sent
    refund_second_capture   (local) of a capture that makes no order, in full
    try_again               a person's, after a failure or a lost answer

Each writes the refund, or its next try, with the fact that starts the call to the
PSP. Persistence functions take the connection first and never commit.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Literal

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_all, has_row, one_row, one_value

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.matching import undo_clearings
from mor.checkout.quotes import read_made_quote
from mor.checkout.sessions import read_address, session_by_id
from mor.db.connect import Connection
from mor.disputes.store import has_open_dispute, refund_blocker
from mor.ids import (
    ActorId,
    MarketLoadId,
    OrderId,
    PaymentAttemptId,
    RefundId,
    ReturnRequestId,
    new_uuid7,
)
from mor.ledger.store import record_entry
from mor.markets.fx import FxMissing, chained_rate
from mor.markets.store import read_fx_rates
from mor.messaging.facts import RefundRequestedV1, RefundRetriedV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.confirmations import may_be_sent, read_confirmation
from mor.orders.flow import service_carrier
from mor.orders.records import ConfirmationState
from mor.orders.store import LockedOrder, Order
from mor.payments.attempts import LockedAttempt, lock_attempt
from mor.payments.transitions import AttemptState
from mor.psp.accounts import read_psp_account
from mor.refunds.amounts import (
    RefundedLine,
    RefundPart,
    Share,
    order_shares,
    refund_parts,
    total_of,
)
from mor.refunds.entries import (
    PASSING_ROUNDING,
    OrderScope,
    Passed,
    Released,
    besides_goods,
    passed_on,
    released_entry,
    released_key,
    request_entry,
    second_capture_entry,
    sum_of,
)
from mor.refunds.records import (
    OrderRefundReason,
    RefundBearer,
    RefundReason,
    RefundState,
    bearer_of,
    never_sent,
)
from mor.refunds.store import insert_try, lock_refund, set_state, tries_of
from mor.shipments.records import Shipment


SECOND_CAPTURE = Actor(ActorKind.SYSTEM, ActorId("refund_second_capture"))
CANCEL_REFUND = Actor(ActorKind.SYSTEM, ActorId("shipment_cancel_refund"))


@dataclass(frozen=True)
class RefundUnits:
    line: int  # the order line, 0 first
    quantity: int


@dataclass(frozen=True)
class RefundMade:
    refund_id: RefundId
    amount: Money


@dataclass(frozen=True)
class NotRefundable:
    """`not_everything`: an order that is not sent goes back whole. `not_confirmed`: it
    waits for its merchant, or will not be sent. `whole_only`: the PSP
    gives no parts back. `no_amount`: the units cost the buyer nothing. `disputed` and
    `taken_by_dispute`: as `mor.disputes.store.RefundBlocker` says."""

    reason: Literal[
        "no_units",
        "unknown_line",
        "more_than_left",
        "not_everything",
        "not_confirmed",
        "whole_only",
        "no_amount",
        "disputed",
        "taken_by_dispute",
    ]


@dataclass(frozen=True, kw_only=True)
class _LineSums:
    line_no: int
    units: int
    goods: int
    fees: int
    conversion_fee: int
    border: int
    tax: int


async def _refunded_lines(
    conn: Connection, order_id: OrderId, count: int
) -> list[RefundedLine]:
    """What every refund of the order gave back, a failed one's too: its buyer is
    still owed it."""
    sums = await fetch_all(
        conn,
        """
        SELECT l.line_no, sum(l.quantity)::bigint AS units,
               sum(l.goods_minor)::bigint AS goods, sum(l.fees_minor)::bigint AS fees,
               sum(l.conversion_fee_minor)::bigint AS conversion_fee,
               sum(l.border_minor)::bigint AS border, sum(l.tax_minor)::bigint AS tax
        FROM refund_line l JOIN refund r ON r.id = l.refund_id
        WHERE r.order_id = %(order)s AND l.line_no IS NOT NULL
        GROUP BY l.line_no ORDER BY l.line_no
        """,
        {"order": order_id},
        _LineSums,
    )
    refunded = [RefundedLine(0, Share())] * count
    for line in sums:
        refunded[line.line_no] = RefundedLine(
            line.units,
            Share(
                goods=line.goods,
                fees=line.fees,
                conversion_fee=line.conversion_fee,
                border=line.border,
                tax=line.tax,
            ),
        )
    return refunded


@dataclass(frozen=True)
class _PassedSums:
    of_refund: int
    merchant: int


async def _passed_before(
    conn: Connection, order_id: OrderId, currency: Currency, to: Currency
) -> Passed:
    sums = await one_row(
        conn,
        """
        SELECT coalesce(sum(passed_on_minor), 0)::bigint AS of_refund,
               coalesce(sum(merchant_amount_minor), 0)::bigint AS merchant
        FROM refund WHERE order_id = %(order)s
        """,
        {"order": order_id},
        _PassedSums,
    )
    return Passed(Money(sums.of_refund, currency), Money(sums.merchant, to))


@dataclass(frozen=True)
class _Conversion:
    """Of what the merchant bears."""

    passed: Passed
    rate: Fraction
    load_id: MarketLoadId


async def _insert_refund(
    conn: Connection,
    attempt_id: PaymentAttemptId,
    order_id: OrderId | None,
    return_id: ReturnRequestId | None,
    reason: RefundReason,
    bearer: RefundBearer | None,
    amount: Money,
    conversion: _Conversion | None,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> RefundId:
    """The refund with its first try and the fact that starts it. The number is
    taken under the lock of the order, or of the attempt that has none."""
    refund_id = RefundId(new_uuid7(now, rng))
    number = await one_value(
        conn,
        "SELECT coalesce(max(number), 0) + 1 FROM refund WHERE attempt_id = %(a)s",
        {"a": attempt_id},
        int,
    )
    passed = None if conversion is None else conversion.passed
    await conn.execute(
        """
        INSERT INTO refund
          (id, attempt_id, order_id, return_id, number, reason, bearer, amount_minor,
          currency,
           state, passed_on_minor, merchant_amount_minor, merchant_currency,
           rate_numerator, rate_denominator, market_load_id, rounding, actor_kind,
           actor_id, requested_at, updated_at)
        VALUES (%(id)s, %(attempt)s, %(order)s, %(return_id)s, %(number)s,
                %(reason)s, %(bearer)s,
                %(amount_minor)s, %(currency)s, %(state)s, %(passed_on_minor)s,
                %(merchant_amount_minor)s, %(merchant_currency)s, %(rate_numerator)s,
                %(rate_denominator)s, %(load)s, %(rounding)s, %(actor_kind)s,
                %(actor_id)s, %(now)s, %(now)s)
        """,
        {
            "id": refund_id,
            "attempt": attempt_id,
            "order": order_id,
            "return_id": return_id,
            "number": number,
            "reason": reason,
            "bearer": bearer,
            "amount_minor": amount.amount_minor,
            "currency": amount.currency,
            "state": RefundState.REQUESTED,
            "passed_on_minor": passed.of_refund.amount_minor if passed else None,
            "merchant_amount_minor": passed.merchant.amount_minor if passed else None,
            "merchant_currency": passed.merchant.currency if passed else None,
            "rate_numerator": conversion.rate.numerator if conversion else None,
            "rate_denominator": conversion.rate.denominator if conversion else None,
            "load": conversion.load_id if conversion else None,
            "rounding": PASSING_ROUNDING if conversion else None,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )
    await insert_try(conn, refund_id, 1, actor, now, rng)
    await append_fact(
        conn,
        RefundRequestedV1(refund_id=refund_id, payment_attempt_id=attempt_id),
        actor,
        now,
        rng,
    )
    return refund_id


async def _insert_lines(
    conn: Connection, refund_id: RefundId, parts: Sequence[RefundPart]
) -> None:
    for part in parts:
        await conn.execute(
            """
            INSERT INTO refund_line
              (refund_id, line_no, quantity, goods_minor, fees_minor,
               conversion_fee_minor, shipping_minor, duty_paid_fee_minor,
               border_minor, tax_minor)
            VALUES (%(refund)s, %(line_no)s, %(quantity)s, %(goods)s, %(fees)s,
                    %(conversion_fee)s, %(shipping)s, %(duty_paid_fee)s, %(border)s,
                    %(tax)s)
            """,
            {
                "refund": refund_id,
                "line_no": part.line,
                "quantity": part.units,
                "goods": part.share.goods,
                "fees": part.share.fees,
                "conversion_fee": part.share.conversion_fee,
                "shipping": part.share.shipping,
                "duty_paid_fee": part.share.duty_paid_fee,
                "border": part.share.border,
                "tax": part.share.tax,
            },
        )


async def request_refund(
    conn: Connection,
    order: LockedOrder,
    reason: OrderRefundReason,
    asked: Sequence[RefundUnits],
    actor: Actor,
    now: datetime,
    rng: random.Random,
    return_id: ReturnRequestId | None = None,
) -> RefundMade | NotRefundable:
    """The order's lock keeps its refunds together within what was captured, and a
    unit is refunded once. Nothing is written before a refusal. `return_id`: the
    return whose units these are, refunded once."""
    if not never_sent(reason) and not may_be_sent(
        await read_confirmation(conn, order.id)
    ):
        return NotRefundable("not_confirmed")
    session = await session_by_id(conn, order.session_id)
    assert session is not None, order.id
    sold = session.lines
    units = [0] * len(sold)
    for wanted in asked:
        if not 0 <= wanted.line < len(sold):
            return NotRefundable("unknown_line")
        if wanted.quantity < 1:
            return NotRefundable("no_units")
        units[wanted.line] += wanted.quantity
    if sum(units) == 0:
        return NotRefundable("no_units")
    before = await _refunded_lines(conn, order.id, len(sold))
    for number, line in enumerate(sold):
        left = line.quantity - before[number].units
        if units[number] > left:
            return NotRefundable("more_than_left")
        if never_sent(reason) and units[number] < left:
            return NotRefundable("not_everything")

    quote = await read_made_quote(conn, order.quote_id)
    parts = refund_parts(
        order_shares(quote, order.option_no, sold), sold, before, units
    )
    share = sum_of(parts)
    amount = Money(total_of(share), quote.currency)
    if amount.amount_minor == 0:
        return NotRefundable("no_amount")
    # Order, then attempt: no step that holds an attempt locks an order. A dispute
    # opens under the attempt's lock (docs/design-disputes.md §2).
    attempt = await lock_attempt(conn, order.attempt_id)
    assert attempt.state == AttemptState.CAPTURED, order.id
    held_up = await refund_blocker(conn, attempt, amount)
    if held_up is not None:
        return NotRefundable(held_up)
    account = await read_psp_account(conn, attempt.psp_account_id)
    assert account is not None, order.id
    if not account.partial_refunds and amount != attempt.amount:
        return NotRefundable("whole_only")

    bearer = bearer_of(reason)
    conversion: _Conversion | None = None
    match bearer:
        case RefundBearer.OURS:
            pass
        case RefundBearer.MERCHANT:
            to = sold[0].unit_price.currency
            priced_in = chained_rate(
                await read_fx_rates(conn, quote.load_id), to, quote.currency
            )
            # The quote converted the merchant's price by it.
            assert not isinstance(priced_in, FxMissing), order.id
            passed_before = await _passed_before(conn, order.id, quote.currency, to)
            borne = Money(besides_goods(reason, share), quote.currency)
            conversion = _Conversion(
                passed_on(borne, passed_before, 1 / priced_in),
                1 / priced_in,
                quote.load_id,
            )
    address = await read_address(conn, order.address_id)
    assert address is not None, order.id
    service = quote.options[order.option_no].service
    refund_id = await _insert_refund(
        conn,
        attempt.id,
        order.id,
        return_id,
        reason,
        bearer,
        amount,
        conversion,
        actor,
        now,
        rng,
    )
    await _insert_lines(conn, refund_id, parts)
    await record_entry(
        conn,
        request_entry(
            refund_id,
            reason,
            parts,
            sold,
            quote.currency,
            None if conversion is None else conversion.passed,
            OrderScope(
                order_id=order.id,
                psp_account_id=account.id,
                merchant_id=order.merchant_id,
                country=address.country,
                carrier=await service_carrier(conn, quote.load_id, service),
            ),
            actor,
            now,
            rng,
        ),
    )
    return RefundMade(refund_id, amount)


async def units_left(conn: Connection, order: Order) -> list[RefundUnits]:
    """Every unit of the order not refunded yet. A step that decides by it holds the
    order's lock; a page only shows it."""
    session = await session_by_id(conn, order.session_id)
    assert session is not None, order.id
    before = await _refunded_lines(conn, order.id, len(session.lines))
    left: list[RefundUnits] = []
    for number, line in enumerate(session.lines):
        units = line.quantity - before[number].units
        if units > 0:
            left.append(RefundUnits(number, units))
    return left


# --- a cancelled order ---------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _HeldSums:
    shipping: int
    duties: int
    merchants: int  # of the two, what the merchant bore


async def _release_held(
    conn: Connection, order: LockedOrder, now: datetime, rng: random.Random
) -> bool:
    """What earlier refunds gave back of what we held for the carrier was borne by
    the merchant or by us, as the carrier was still owed it. Now it is not. False:
    there was none, or it is released already."""
    if await has_row(
        conn,
        "SELECT 1 FROM journal_entry WHERE idempotency_key = %(key)s",
        {"key": released_key(order.id)},
    ):
        return False
    sums = await one_row(
        conn,
        """
        SELECT coalesce(sum(l.shipping_minor), 0)::bigint AS shipping,
               coalesce(sum(l.duty_paid_fee_minor + l.border_minor), 0)::bigint
                 AS duties,
               coalesce(sum(l.shipping_minor + l.duty_paid_fee_minor + l.border_minor)
                 FILTER (WHERE r.bearer = 'merchant'), 0)::bigint AS merchants
        FROM refund_line l JOIN refund r ON r.id = l.refund_id
        WHERE r.order_id = %(order)s AND r.reason <> %(cancelled)s
        """,
        {"order": order.id, "cancelled": RefundReason.CANCELLED},
        _HeldSums,
    )
    if sums.shipping + sums.duties == 0:
        return False
    session = await session_by_id(conn, order.session_id)
    assert session is not None, order.id
    quote = await read_made_quote(conn, order.quote_id)
    given: Passed | None = None
    if sums.merchants != 0:
        to = session.lines[0].unit_price.currency
        priced_in = chained_rate(
            await read_fx_rates(conn, quote.load_id), to, quote.currency
        )
        assert not isinstance(priced_in, FxMissing), order.id  # as the quote did
        given = passed_on(
            Money(-sums.merchants, quote.currency),
            await _passed_before(conn, order.id, quote.currency, to),
            1 / priced_in,
        )
    service = quote.options[order.option_no].service
    await record_entry(
        conn,
        released_entry(
            order.id,
            Released(
                shipping=sums.shipping,
                duties=sums.duties,
                ours=sums.shipping + sums.duties - sums.merchants,
                merchant=given,
            ),
            quote.currency,
            await service_carrier(conn, quote.load_id, service),
            order.merchant_id,
            CANCEL_REFUND,
            now,
            rng,
        ),
    )
    return True


async def refund_cancelled(
    conn: Connection,
    order: LockedOrder,
    shipment: Shipment,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `shipment_cancel_refund`, the order locked: every unit not refunded
    yet goes back, and nothing stays held for a carrier that carries nothing."""
    await undo_clearings(conn, shipment, CANCEL_REFUND, now, rng)
    released = await _release_held(conn, order, now, rng)
    left = await units_left(conn, order)
    if not left:
        return Applied() if released else Stale()
    made = await request_refund(
        conn, order, RefundReason.CANCELLED, left, CANCEL_REFUND, now, rng
    )
    match made:
        case RefundMade():
            return Applied()
        case NotRefundable(reason=reason):
            # An open dispute's end runs this again; one that took the money left
            # nothing to give. Else the units left are asked for, whole; and where
            # the PSP gives no parts back, no earlier refund left any.
            assert reason in ("no_amount", "disputed", "taken_by_dispute"), (
                order.id,
                reason,
            )
            return Applied() if released else Stale()


async def refund_unsent(
    conn: Connection,
    order: LockedOrder,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> bool:
    """All of an order that waited for its merchant and is not sent: it has no shipment,
    and no refund was made while it waited. False: refunded before, or a dispute has the
    money; once an open one ends, this runs again (`mor.disputes.resuming`)."""
    confirmation = await read_confirmation(conn, order.id)
    assert confirmation is not None, order.id
    match confirmation.state:
        case ConfirmationState.OUT_OF_STOCK | ConfirmationState.TIMED_OUT:
            reason = RefundReason.OUT_OF_STOCK
        case ConfirmationState.CANCELLED:
            reason = RefundReason.CANCELLED
        case ConfirmationState.AWAITING_MERCHANT | ConfirmationState.CONFIRMED:
            raise AssertionError(f"{order.id} {confirmation.state}, not ended")
    left = await units_left(conn, order)
    if not left:
        return False
    made = await request_refund(conn, order, reason, left, actor, now, rng)
    match made:
        case RefundMade():
            return True
        case NotRefundable(reason=refused):
            assert refused in ("no_amount", "disputed", "taken_by_dispute"), (
                order.id,
                refused,
            )
            return False


async def refund_second_capture(
    conn: Connection, attempt: LockedAttempt, now: datetime, rng: random.Random
) -> ConsumerOutcome:
    """Consumer `refund_second_capture`, the attempt locked: what the PSP took is
    booked and owed back whole, once."""
    assert attempt.state == AttemptState.CAPTURED_AGAIN, attempt.id
    refunded = await has_row(
        conn,
        "SELECT 1 FROM refund WHERE attempt_id = %(attempt)s",
        {"attempt": attempt.id},
    )
    if refunded:
        return Stale()
    refund_id = await _insert_refund(
        conn,
        attempt.id,
        None,
        None,
        RefundReason.SECOND_CAPTURE,
        None,
        attempt.amount,
        None,
        SECOND_CAPTURE,
        now,
        rng,
    )
    await record_entry(
        conn,
        second_capture_entry(
            refund_id,
            attempt.psp_account_id,
            attempt.amount,
            SECOND_CAPTURE,
            now,
            rng,
        ),
    )
    return Applied()


@dataclass(frozen=True)
class TriedAgain:
    number: int


@dataclass(frozen=True)
class NotStuck:
    """It is under way, or paid."""

    state: RefundState


@dataclass(frozen=True)
class TriedSince:
    """Another try was made after the one the person saw."""

    number: int  # the newest


@dataclass(frozen=True)
class DisputeOpen:
    """The PSP refunds nothing of a payment while a dispute of it is open."""


async def try_again(
    conn: Connection,
    refund_id: RefundId,
    seen: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> TriedAgain | NotStuck | TriedSince | DisputeOpen:
    """The next try, with a key of its own. After a lost answer the person has
    looked at the PSP first: it may have paid already. `seen`: the newest try they
    decided on, so a form sent twice never makes two."""
    refund = await lock_refund(conn, refund_id)
    match refund.state:
        case RefundState.FAILED | RefundState.NEEDS_PERSON:
            pass
        case RefundState.REQUESTED | RefundState.PENDING | RefundState.SUCCEEDED:
            return NotStuck(refund.state)
    tries = await tries_of(conn, refund.id)
    newest = tries[-1].number
    if newest != seen:
        return TriedSince(newest)
    # Without the attempt's lock, which no step takes while it holds a refund: a
    # dispute that opens beside this finds the try already on its way.
    if await has_open_dispute(conn, refund.attempt_id):
        return DisputeOpen()
    number = newest + 1
    await insert_try(conn, refund.id, number, actor, now, rng)
    await set_state(conn, refund, RefundState.REQUESTED, now)
    await append_fact(
        conn,
        RefundRetriedV1(refund_id=refund.id, payment_attempt_id=refund.attempt_id),
        actor,
        now,
        rng,
    )
    return TriedAgain(number)
