"""Who bears a difference a carrier's line left (docs/design-carrier-invoices.md
§6), decided by a person on the staff pages:

    decide        one case, under its shipment's row lock: what the decision
                  before it booked is reversed, then the merchant's part booked
    decide_small  every open case of one invoice and group up to an amount, as
                  ours, which books nothing

The highest number of a case is in force. A person decides the number the page
showed as the next, so two who decide one case, or one form sent twice, make one
decision: the key (case, number) refuses the other. The shipment's lock keeps what
the merchant bears of all its differences together from falling below zero.

Persistence functions take the connection first and never commit.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Literal

from postgresql_kit.rows import fetch_one, has_row, one_row, one_value

from mor.audit import Actor
from mor.carrier_invoices.attribution import (
    PASSING_ROUNDING,
    NotPassable,
    PassedOn,
    passed_on,
)
from mor.carrier_invoices.entries import decision_entry, reversal_entry
from mor.carrier_invoices.records import (
    VarianceBearer,
    VarianceCause,
    merchant_caused,
    unexplained,
)
from mor.carriers.port import ChargeGroup
from mor.db.connect import Connection
from mor.ids import CarrierInvoiceId, MarketLoadId, MerchantId, VarianceCaseId
from mor.ledger.store import record_entry
from mor.markets.fx import FxMissing, chained_rate
from mor.markets.store import read_fx_rates
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.shipments.records import LockedShipment, OfReturn, Shipment


# --- what the merchant would bear ---------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Terms:
    merchant_id: MerchantId
    load_id: MarketLoadId
    quote_currency: Currency
    merchant_currency: Currency


@dataclass(frozen=True, kw_only=True)
class MerchantShare:
    """What a decision that the merchant bears a case would do now."""

    merchant_id: MerchantId
    charged: Money  # what it bears of the shipment's other cases, together
    rate: Fraction  # units of its currency per unit of the bill's
    load_id: MarketLoadId  # the quote's, which the rate is from
    of_return: bool
    passed: PassedOn | NotPassable


async def _charged_for_others(
    conn: Connection, shipment: Shipment, case_id: VarianceCaseId
) -> int:
    """By the decisions in force on the shipment's other cases, all in the
    currency of its order's first line."""
    return await one_value(
        conn,
        """
        SELECT coalesce(sum(d.merchant_amount_minor), 0)::bigint
        FROM variance_case v
        JOIN variance_decision d ON d.case_id = v.id
        WHERE v.shipment_id = %(shipment)s AND v.id <> %(case)s
          AND NOT EXISTS (SELECT 1 FROM variance_decision later
                          WHERE later.case_id = d.case_id
                            AND later.number > d.number)
        """,
        {"shipment": shipment.id, "case": case_id},
        int,
    )


async def merchant_share(
    conn: Connection, shipment: Shipment, case_id: VarianceCaseId, difference: Money
) -> MerchantShare:
    """At the quote's rates, through the buyer's currency, as the quote converted
    both the carrier's price and the merchant's: a merchant priced in the
    carrier's currency bears exactly what was billed. Both rates are there: the
    match needed the one, the quote the other."""
    terms = await one_row(
        conn,
        """
        SELECT o.merchant_id, q.market_load_id AS load_id,
               q.currency AS quote_currency,
               l.currency AS merchant_currency
        FROM order_ o
        JOIN quote q ON q.id = o.quote_id
        JOIN checkout_session_line l ON l.session_id = o.session_id AND l.line_no = 0
        WHERE o.id = %(order)s
        """,
        {"order": shipment.order_id},
        _Terms,
    )
    fx_rates = await read_fx_rates(conn, terms.load_id)
    billed_in = chained_rate(fx_rates, difference.currency, terms.quote_currency)
    priced_in = chained_rate(fx_rates, terms.merchant_currency, terms.quote_currency)
    assert not isinstance(billed_in, FxMissing), case_id
    assert not isinstance(priced_in, FxMissing), case_id
    rate = billed_in / priced_in
    charged = await _charged_for_others(conn, shipment, case_id)
    return MerchantShare(
        merchant_id=terms.merchant_id,
        charged=Money(charged, terms.merchant_currency),
        rate=rate,
        load_id=terms.load_id,
        of_return=isinstance(shipment.journey, OfReturn),
        passed=passed_on(difference, charged, terms.merchant_currency, rate),
    )


# --- one case -----------------------------------------------------------------


@dataclass(frozen=True)
class _Case:
    id: VarianceCaseId
    difference_minor: int
    currency: Currency


@dataclass(frozen=True, kw_only=True)
class _InForce:
    number: int
    passed_on_minor: int | None
    merchant_amount_minor: int | None
    merchant_currency: Currency | None


@dataclass(frozen=True)
class Verdict:
    bearer: VarianceBearer
    cause: VarianceCause
    note: str


# Why a case is not decided so. `credit_passed_on`: a credit given to the merchant
# rests on what this case charged it, so that credit is decided again first.
type VerdictBlocker = (
    Literal["not_the_merchants_cause", "note_missing", "credit_passed_on"] | NotPassable
)
type NotDecidedReason = Literal["decided_meanwhile"] | VerdictBlocker


@dataclass(frozen=True)
class Decided:
    number: int
    passed: PassedOn | None  # None: ours


@dataclass(frozen=True)
class NotDecided:
    reason: NotDecidedReason


def verdict_blocker(verdict: Verdict, share: MerchantShare) -> VerdictBlocker | None:
    """Why this cannot be decided now; for the page and for `decide`."""
    if unexplained(verdict.cause, verdict.note):
        return "note_missing"
    match verdict.bearer:
        case VarianceBearer.OURS:
            if share.charged.amount_minor < 0:
                return "credit_passed_on"
            return None
        case VarianceBearer.MERCHANT:
            if not merchant_caused(verdict.cause) or (
                verdict.cause == VarianceCause.RETURN_LABEL and not share.of_return
            ):
                return "not_the_merchants_cause"
            if not isinstance(share.passed, PassedOn):
                return share.passed
            borne = share.charged.amount_minor + share.passed.merchant.amount_minor
            return "credit_passed_on" if borne < 0 else None


async def _insert_decision(
    conn: Connection,
    case_id: VarianceCaseId,
    number: int,
    verdict: Verdict,
    passed: PassedOn | None,
    share: MerchantShare,
    actor: Actor,
    now: datetime,
) -> bool:
    """False: someone else made this decision number first."""
    return await has_row(
        conn,
        """
        INSERT INTO variance_decision
          (case_id, number, bearer, cause, note, passed_on_minor,
           merchant_amount_minor, merchant_currency, rate_numerator,
           rate_denominator, market_load_id, rounding, actor_kind, actor_id,
           decided_at)
        VALUES (%(case)s, %(number)s, %(bearer)s, %(cause)s, %(note)s,
                %(passed_on_minor)s, %(merchant_amount_minor)s,
                %(merchant_currency)s, %(rate_numerator)s, %(rate_denominator)s,
                %(load)s, %(rounding)s, %(actor_kind)s, %(actor_id)s, %(now)s)
        ON CONFLICT (case_id, number) DO NOTHING
        RETURNING case_id
        """,
        {
            "case": case_id,
            "number": number,
            "bearer": verdict.bearer,
            "cause": verdict.cause,
            "note": verdict.note,
            "passed_on_minor": passed.of_difference.amount_minor if passed else None,
            "merchant_amount_minor": passed.merchant.amount_minor if passed else None,
            "merchant_currency": passed.merchant.currency if passed else None,
            "rate_numerator": share.rate.numerator if passed else None,
            "rate_denominator": share.rate.denominator if passed else None,
            "load": share.load_id if passed else None,
            "rounding": PASSING_ROUNDING if passed else None,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )


async def decide(
    conn: Connection,
    shipment: LockedShipment,
    case_id: VarianceCaseId,
    number: int,
    verdict: Verdict,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Decided | NotDecided:
    """A case of this shipment. `number`: the decision the person was shown as the
    next. Nothing is written before a refusal."""
    case = await one_row(
        conn,
        """
        SELECT id, difference_minor, currency FROM variance_case
        WHERE id = %(case)s AND shipment_id = %(shipment)s
        """,
        {"case": case_id, "shipment": shipment.id},
        _Case,
    )
    before = await fetch_one(
        conn,
        """
        SELECT number, passed_on_minor, merchant_amount_minor, merchant_currency
        FROM variance_decision WHERE case_id = %(case)s
        ORDER BY number DESC LIMIT 1
        """,
        {"case": case_id},
        _InForce,
    )
    if number != (1 if before is None else before.number + 1):
        return NotDecided("decided_meanwhile")
    difference = Money(case.difference_minor, case.currency)
    share = await merchant_share(conn, shipment, case_id, difference)
    blocker = verdict_blocker(verdict, share)
    if blocker is not None:
        return NotDecided(blocker)
    passed: PassedOn | None = None
    match verdict.bearer:
        case VarianceBearer.OURS:
            pass
        case VarianceBearer.MERCHANT:
            assert isinstance(share.passed, PassedOn), "refused above"
            passed = share.passed
    if not await _insert_decision(
        conn, case_id, number, verdict, passed, share, actor, now
    ):
        return NotDecided("decided_meanwhile")
    if before is not None and before.merchant_amount_minor is not None:
        # The table's CHECK: a merchant's decision has all its amounts.
        assert before.passed_on_minor is not None, case_id
        assert before.merchant_currency is not None, case_id
        booked = PassedOn(
            Money(before.passed_on_minor, case.currency),
            Money(before.merchant_amount_minor, before.merchant_currency),
        )
        await record_entry(
            conn,
            reversal_entry(
                case_id,
                before.number,
                booked,
                shipment.carrier,
                shipment.order_id,
                share.merchant_id,
                actor,
                now,
                rng,
            ),
        )
    if passed is not None:
        await record_entry(
            conn,
            decision_entry(
                case_id,
                number,
                passed,
                shipment.carrier,
                shipment.order_id,
                share.merchant_id,
                actor,
                now,
                rng,
            ),
        )
    return Decided(number, passed)


# --- the small ones of an invoice ---------------------------------------------


@dataclass(frozen=True)
class DecidedSmall:
    cases: int


async def decide_small(
    conn: Connection,
    invoice_id: CarrierInvoiceId,
    group: ChargeGroup,
    up_to_minor: int,
    cause: VarianceCause,
    note: str,
    actor: Actor,
    now: datetime,
) -> DecidedSmall | Literal["note_missing"]:
    """Every case of the invoice and group nobody decided, whose difference is at
    most `up_to_minor` either way, in the invoice's currency: ours. Without the
    shipments' locks: a first decision that a case is ours changes nothing the
    merchant bears, and its key refuses one made meanwhile."""
    if unexplained(cause, note):
        return "note_missing"
    decided = await one_value(
        conn,
        """
        WITH made AS (
          INSERT INTO variance_decision
            (case_id, number, bearer, cause, note, actor_kind, actor_id, decided_at)
          SELECT v.id, 1, %(ours)s, %(cause)s, %(note)s, %(actor_kind)s,
                 %(actor_id)s, %(now)s
          FROM variance_case v
          JOIN carrier_invoice_line l ON l.id = v.line_id
          WHERE l.invoice_id = %(invoice)s AND v.charge_group = %(charge_group)s
            AND abs(v.difference_minor) <= %(up_to)s
            AND NOT EXISTS (SELECT 1 FROM variance_decision d WHERE d.case_id = v.id)
          ORDER BY v.id
          ON CONFLICT (case_id, number) DO NOTHING
          RETURNING case_id
        )
        SELECT count(*) FROM made
        """,
        {
            "ours": VarianceBearer.OURS,
            "cause": cause,
            "note": note,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
            "invoice": invoice_id,
            "charge_group": group,
            "up_to": up_to_minor,
        },
        int,
    )
    return DecidedSmall(decided)
