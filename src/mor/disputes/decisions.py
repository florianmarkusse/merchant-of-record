"""Who bears a lost dispute, decided by a person (docs/design-disputes.md §3).

It is ours until then. The highest number is in force, for the loss it was made on: a
late win takes back both, and a loss after that is decided anew. A person decides the
number they were shown as the next, so two who decide one dispute, or one form sent
twice, make one decision.

Persistence functions take the connection first and never commit.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Literal

from postgresql_kit.rows import fetch_one, one_row, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.disputes.entries import (
    BEARING_ROUNDING,
    MerchantLoss,
    conversion_fee_in,
    decision_entry,
    merchant_loss,
)
from mor.disputes.records import DisputeBearer, DisputeCause, merchant_caused
from mor.disputes.store import (
    Dispute,
    LockedDispute,
    lock_dispute,
    newest_decision,
    read_dispute,
    undo_decision,
)
from mor.ids import DisputeId, MarketLoadId, MerchantId, OrderId
from mor.ledger.account import AccountKind
from mor.ledger.store import record_entry
from mor.markets.fx import FxMissing, chained_rate
from mor.markets.store import read_fx_rates
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.posting import capture_key
from mor.payments.attempts import Attempt, lock_attempt
from mor.shipments.records import TrackingStatus
from mor.shipments.store import order_shipment


@dataclass(frozen=True)
class DisputeVerdict:
    bearer: DisputeBearer
    cause: DisputeCause
    note: str


# `not_settled`: the PSP's fee is known only once each debit was in its settlement.
type NotDecidedReason = Literal[
    "decided_meanwhile",
    "not_lost",
    "note_missing",
    "not_the_merchants_cause",
    "no_order",
    "carrier_lost_it",
    "not_settled",
]


@dataclass(frozen=True)
class DisputeDecided:
    number: int
    borne: MerchantLoss | None  # None: ours


@dataclass(frozen=True)
class DisputeNotDecided:
    reason: NotDecidedReason


# --- what the merchant would bear --------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Terms:
    order_id: OrderId
    merchant_id: MerchantId
    load_id: MarketLoadId
    merchant_currency: Currency


async def _terms(conn: Connection, attempt: Attempt) -> _Terms | None:
    """None for a second capture, whose money was never the merchant's."""
    return await fetch_one(
        conn,
        """
        SELECT o.id AS order_id, o.merchant_id, q.market_load_id AS load_id,
               l.currency AS merchant_currency
        FROM order_ o
        JOIN quote q ON q.id = o.quote_id
        JOIN checkout_session_line l ON l.session_id = o.session_id AND l.line_no = 0
        WHERE o.attempt_id = %(attempt)s
        """,
        {"attempt": attempt.id},
        _Terms,
    )


@dataclass(frozen=True)
class _Settled:
    all_in: bool  # each time it took money was in the settlement
    fee_minor: int


async def _settled(conn: Connection, dispute: Dispute) -> _Settled:
    return await one_row(
        conn,
        """
        SELECT (SELECT count(*) FROM dispute_event e
                WHERE e.dispute_id = %(dispute)s AND e.kind = 'funds_taken')
               <= count(*) FILTER (WHERE l.type = 'dispute') AS all_in,
               coalesce(sum(l.fee_minor), 0)::bigint AS fee_minor
        FROM settlement_line l
        WHERE l.account_id = %(account)s AND l.provider_dispute_id = %(theirs)s
          AND l.state = 'booked'
        """,
        {
            "dispute": dispute.id,
            "account": dispute.psp_account_id,
            "theirs": dispute.provider_dispute_id,
        },
        _Settled,
    )


async def _conversion_fee(
    conn: Connection, dispute: Dispute, attempt: Attempt, order_id: OrderId
) -> int:
    """Of the fee the capture booked, less what refunds and the payment's other
    disputes took from it."""
    collected = await one_value(
        conn,
        """
        SELECT coalesce(-sum(l.amount_minor), 0)::bigint
        FROM journal_line l JOIN journal_entry e ON e.id = l.entry_id
        WHERE e.idempotency_key = %(key)s AND l.account_kind = %(kind)s
        """,
        {"key": capture_key(attempt.id), "kind": AccountKind.FX_FEE_COLLECTED},
        int,
    )
    refunded = await one_value(
        conn,
        """
        SELECT coalesce(sum(l.conversion_fee_minor), 0)::bigint
        FROM refund_line l JOIN refund r ON r.id = l.refund_id
        WHERE r.order_id = %(order)s AND r.bearer = 'merchant'
        """,
        {"order": order_id},
        int,
    )
    for_others = await one_value(
        conn,
        """
        SELECT coalesce(sum(c.conversion_fee_minor), 0)::bigint
        FROM dispute d
        JOIN dispute_decision c ON c.dispute_id = d.id AND c.loss = d.losses
        WHERE d.attempt_id = %(attempt)s AND d.id <> %(dispute)s AND d.borne_minor > 0
          AND NOT EXISTS (SELECT 1 FROM dispute_decision later
                          WHERE later.dispute_id = c.dispute_id
                            AND later.number > c.number)
        """,
        {"attempt": attempt.id, "dispute": dispute.id},
        int,
    )
    return conversion_fee_in(
        dispute.borne_minor,
        attempt.amount.amount_minor,
        collected,
        refunded + for_others,
    )


@dataclass(frozen=True, kw_only=True)
class _Share:
    """What a decision that the merchant bears it does now. `rate`: units of its
    currency per unit of the dispute's, by the quote's load."""

    borne: MerchantLoss
    order_id: OrderId
    merchant_id: MerchantId
    rate: Fraction
    load_id: MarketLoadId


async def _merchants_share(
    conn: Connection, dispute: Dispute, attempt: Attempt, cause: DisputeCause
) -> _Share | DisputeNotDecided:
    if not merchant_caused(cause):
        return DisputeNotDecided("not_the_merchants_cause")
    terms = await _terms(conn, attempt)
    if terms is None:
        return DisputeNotDecided("no_order")
    if cause == DisputeCause.NOT_RECEIVED:
        parcel = await order_shipment(conn, terms.order_id)
        if parcel is not None and parcel.tracking_status == TrackingStatus.LOST:
            return DisputeNotDecided("carrier_lost_it")
    settled = await _settled(conn, dispute)
    if not settled.all_in:
        return DisputeNotDecided("not_settled")
    priced_in = chained_rate(
        await read_fx_rates(conn, terms.load_id),
        terms.merchant_currency,
        dispute.currency,
    )
    # The quote converted the merchant's price by it.
    assert not isinstance(priced_in, FxMissing), dispute.id
    rate = 1 / priced_in
    conversion_fee = await _conversion_fee(conn, dispute, attempt, terms.order_id)
    return _Share(
        borne=merchant_loss(
            Money(dispute.borne_minor, dispute.currency),
            settled.fee_minor,
            conversion_fee,
            terms.merchant_currency,
            rate,
        ),
        order_id=terms.order_id,
        merchant_id=terms.merchant_id,
        rate=rate,
        load_id=terms.load_id,
    )


# --- the decision -------------------------------------------------------------------


async def _insert_decision(
    conn: Connection,
    dispute: LockedDispute,
    number: int,
    verdict: DisputeVerdict,
    share: _Share | None,
    actor: Actor,
    now: datetime,
) -> None:
    borne = None if share is None else share.borne
    await conn.execute(
        """
        INSERT INTO dispute_decision
          (dispute_id, number, loss, bearer, cause, note, lost_minor, fee_minor,
           conversion_fee_minor, merchant_amount_minor, merchant_currency,
           rate_numerator, rate_denominator, market_load_id, rounding, actor_kind,
           actor_id, decided_at)
        VALUES (%(dispute)s, %(number)s, %(loss)s, %(bearer)s, %(cause)s, %(note)s,
                %(lost_minor)s, %(fee_minor)s, %(conversion_fee_minor)s,
                %(merchant_amount_minor)s, %(merchant_currency)s, %(rate_numerator)s,
                %(rate_denominator)s, %(load)s, %(rounding)s, %(actor_kind)s,
                %(actor_id)s, %(now)s)
        """,
        {
            "dispute": dispute.id,
            "number": number,
            "loss": dispute.losses,
            "bearer": verdict.bearer,
            "cause": verdict.cause,
            "note": verdict.note,
            "lost_minor": dispute.borne_minor,
            "fee_minor": borne.fee_minor if borne else None,
            "conversion_fee_minor": borne.conversion_fee_minor if borne else None,
            "merchant_amount_minor": borne.merchant.amount_minor if borne else None,
            "merchant_currency": borne.merchant.currency if borne else None,
            "rate_numerator": share.rate.numerator if share else None,
            "rate_denominator": share.rate.denominator if share else None,
            "load": share.load_id if share else None,
            "rounding": BEARING_ROUNDING if share else None,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )


async def decide_dispute(
    conn: Connection,
    dispute_id: DisputeId,
    number: int,
    verdict: DisputeVerdict,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> DisputeDecided | DisputeNotDecided:
    """`number`: the decision the person was shown as the next. Under the attempt's
    lock, then the dispute's. Nothing is written before a refusal."""
    named = await read_dispute(conn, dispute_id)
    attempt = await lock_attempt(conn, named.attempt_id)
    dispute = await lock_dispute(conn, named.psp_account_id, named.provider_dispute_id)
    assert dispute is not None, dispute_id  # read above, and never deleted
    before = await newest_decision(conn, dispute.id)
    if number != (1 if before is None else before.number + 1):
        return DisputeNotDecided("decided_meanwhile")
    if dispute.borne_minor == 0:
        return DisputeNotDecided("not_lost")
    if verdict.cause == DisputeCause.OTHER and not verdict.note.strip():
        return DisputeNotDecided("note_missing")
    share: _Share | None = None
    match verdict.bearer:
        case DisputeBearer.OURS:
            pass
        case DisputeBearer.MERCHANT:
            found = await _merchants_share(conn, dispute, attempt, verdict.cause)
            if isinstance(found, DisputeNotDecided):
                return found
            share = found
    await undo_decision(conn, dispute, now, actor, now, rng)
    await _insert_decision(conn, dispute, number, verdict, share, actor, now)
    if share is None:
        return DisputeDecided(number, None)
    await record_entry(
        conn,
        decision_entry(
            dispute.id,
            number,
            share.borne,
            dispute.psp_account_id,
            share.order_id,
            share.merchant_id,
            "booked",
            now,
            actor,
            now,
            rng,
        ),
    )
    return DisputeDecided(number, share.borne)
