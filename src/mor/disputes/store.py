"""Disputes in the database, and `stand`: the one place a dispute changes, booking or
taking back its loss as its state and its money say (docs/design-disputes.md §2, §3).
Every function runs under the caller's transaction and never commits. A dispute is
made, changed and decided on under its attempt's lock, which asking a refund takes too.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal, NewType

from postgresql_kit.rows import fetch_all, fetch_one, one_row, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.disputes.entries import MerchantLoss, decision_entry, loss_entry
from mor.disputes.records import DisputeBearer, is_lost, is_open
from mor.ids import (
    DisputeId,
    MerchantId,
    OrderId,
    PaymentAttemptId,
    PspAccountId,
    PspDisputeId,
    PspEventId,
    new_uuid7,
)
from mor.ledger.store import record_entry
from mor.messaging.facts import DisputeEventReceivedV1
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payments.attempts import Attempt
from mor.psp.port import DisputeEventKind, DisputeReason, DisputeStatus


@dataclass(frozen=True, kw_only=True)
class Dispute:
    id: DisputeId
    psp_account_id: PspAccountId
    provider_dispute_id: PspDisputeId
    attempt_id: PaymentAttemptId
    amount_minor: int
    currency: Currency
    state: DisputeStatus
    respond_by: datetime  # after this the PSP takes no answer
    losses: int
    borne_minor: int


# Read under its row lock, made only by `lock_dispute` (docs/design-messaging.md §5).
LockedDispute = NewType("LockedDispute", Dispute)

_DISPUTE_COLUMNS = """
id, psp_account_id, provider_dispute_id, attempt_id, amount_minor, currency, state,
respond_by, losses, borne_minor
"""


async def read_dispute(conn: Connection, dispute_id: DisputeId) -> Dispute:
    """Every caller holds an id a fact or a page named, which nothing deletes."""
    return await one_row(
        conn,
        f"SELECT {_DISPUTE_COLUMNS} FROM dispute WHERE id = %(dispute)s",
        {"dispute": dispute_id},
        Dispute,
    )


async def lock_dispute(
    conn: Connection, account_id: PspAccountId, theirs: PspDisputeId
) -> LockedDispute | None:
    """By the PSP's id, if we have heard of it; the caller holds its attempt.
    `FOR NO KEY UPDATE`: a dispute is never deleted nor its id changed, and its events
    and decisions are inserted under this lock."""
    found = await fetch_one(
        conn,
        f"""
        SELECT {_DISPUTE_COLUMNS} FROM dispute
        WHERE psp_account_id = %(account)s AND provider_dispute_id = %(theirs)s
        FOR NO KEY UPDATE
        """,
        {"account": account_id, "theirs": theirs},
        Dispute,
    )
    return None if found is None else LockedDispute(found)


async def insert_dispute(
    conn: Connection,
    attempt: Attempt,
    event: DisputeEventReceivedV1,
    state: DisputeStatus,
    now: datetime,
    rng: random.Random,
) -> LockedDispute:
    """Of its first event. The attempt's lock keeps a second one out."""
    dispute = Dispute(
        id=DisputeId(new_uuid7(now, rng)),
        psp_account_id=attempt.psp_account_id,
        provider_dispute_id=event.provider_dispute_id,
        attempt_id=attempt.id,
        amount_minor=event.amount_minor,
        currency=attempt.amount.currency,
        state=state,
        respond_by=event.respond_by,
        losses=0,
        borne_minor=0,
    )
    await conn.execute(
        """
        INSERT INTO dispute
          (id, psp_account_id, provider_dispute_id, attempt_id, amount_minor, currency,
           state, reason, vendor_reason, respond_by, losses, borne_minor, recorded_at,
           updated_at)
        VALUES (%(id)s, %(account)s, %(theirs)s, %(attempt)s, %(amount_minor)s,
                %(currency)s, %(state)s, %(reason)s, %(vendor_reason)s, %(respond_by)s,
                0, 0, %(now)s, %(now)s)
        """,
        {
            "id": dispute.id,
            "account": dispute.psp_account_id,
            "theirs": dispute.provider_dispute_id,
            "attempt": dispute.attempt_id,
            "amount_minor": dispute.amount_minor,
            "currency": dispute.currency,
            "state": state,
            "reason": event.reason,
            "vendor_reason": event.vendor_reason,
            "respond_by": event.respond_by,
            "now": now,
        },
    )
    return LockedDispute(dispute)


# --- its events ---------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class DisputeNews:
    """One event as we keep it, its amount in the dispute's currency."""

    vendor_event_id: PspEventId
    kind: DisputeEventKind
    amount_minor: int
    reason: DisputeReason
    vendor_reason: str
    respond_by: datetime


async def events_of(conn: Connection, dispute_id: DisputeId) -> list[DisputeNews]:
    """In the order they happened, by the PSP's own word; of one moment, by its ids,
    so the order is the same whichever came first."""
    return await fetch_all(
        conn,
        """
        SELECT vendor_event_id, kind, amount_minor, reason, vendor_reason, respond_by
        FROM dispute_event WHERE dispute_id = %(dispute)s
        ORDER BY occurred_at, vendor_event_id
        """,
        {"dispute": dispute_id},
        DisputeNews,
    )


def taken_net(events: Sequence[DisputeNews]) -> int:
    """What the dispute took and did not give back. Below zero while the return is
    known and the debit is not."""
    net = 0
    for event in events:
        match event.kind:
            case DisputeEventKind.FUNDS_TAKEN:
                net += event.amount_minor
            case DisputeEventKind.FUNDS_RETURNED:
                net -= event.amount_minor
            case (
                DisputeEventKind.INQUIRY_OPENED
                | DisputeEventKind.INQUIRY_CLOSED
                | DisputeEventKind.OPENED
                | DisputeEventKind.UNDER_REVIEW
                | DisputeEventKind.WON
                | DisputeEventKind.LOST
                | DisputeEventKind.ACCEPTED
            ):
                pass
    return net


# --- the decision in force ------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class DisputeDecision:
    number: int
    loss: int
    bearer: DisputeBearer
    lost_minor: int
    fee_minor: int | None
    conversion_fee_minor: int | None
    merchant_amount_minor: int | None
    merchant_currency: Currency | None


async def newest_decision(
    conn: Connection, dispute_id: DisputeId
) -> DisputeDecision | None:
    return await fetch_one(
        conn,
        """
        SELECT number, loss, bearer, lost_minor, fee_minor, conversion_fee_minor,
               merchant_amount_minor, merchant_currency
        FROM dispute_decision WHERE dispute_id = %(dispute)s
        ORDER BY number DESC LIMIT 1
        """,
        {"dispute": dispute_id},
        DisputeDecision,
    )


def booked_loss(decision: DisputeDecision, currency: Currency) -> MerchantLoss | None:
    """What the decision booked; None: ours, which books nothing."""
    match decision.bearer:
        case DisputeBearer.OURS:
            return None
        case DisputeBearer.MERCHANT:
            # The table's CHECK: a merchant's decision has all its amounts.
            assert decision.fee_minor is not None, decision
            assert decision.conversion_fee_minor is not None, decision
            assert decision.merchant_amount_minor is not None, decision
            assert decision.merchant_currency is not None, decision
            return MerchantLoss(
                lost=Money(decision.lost_minor, currency),
                fee_minor=decision.fee_minor,
                conversion_fee_minor=decision.conversion_fee_minor,
                merchant=Money(
                    decision.merchant_amount_minor, decision.merchant_currency
                ),
            )


@dataclass(frozen=True)
class DisputedOrder:
    id: OrderId
    merchant_id: MerchantId


async def disputed_order(conn: Connection, dispute: Dispute) -> DisputedOrder:
    """Its payment's order, which a decision against the merchant needs."""
    return await one_row(
        conn,
        "SELECT id, merchant_id FROM order_ WHERE attempt_id = %(attempt)s",
        {"attempt": dispute.attempt_id},
        DisputedOrder,
    )


async def undo_decision(
    conn: Connection,
    dispute: LockedDispute,
    at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """What the decision on the loss that stands booked, if it booked anything."""
    decision = await newest_decision(conn, dispute.id)
    if decision is None or decision.loss != dispute.losses:
        return
    borne = booked_loss(decision, dispute.currency)
    if borne is None:
        return
    order = await disputed_order(conn, dispute)
    await record_entry(
        conn,
        decision_entry(
            dispute.id,
            decision.number,
            borne,
            dispute.psp_account_id,
            order.id,
            order.merchant_id,
            "reversed",
            at,
            actor,
            now,
            rng,
        ),
    )


# --- where it stands ----------------------------------------------------------------


async def stand(
    conn: Connection,
    dispute: LockedDispute,
    state: DisputeStatus,
    events: Sequence[DisputeNews],
    at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> LockedDispute:
    """The dispute by all its events. A loss stands while it is lost and its money is
    gone: the two are told apart and in any order, so each may be what books it, or
    what takes it back with the decision on it. `at`: when that happened."""
    lost = max(0, taken_net(events)) if is_lost(state) else 0
    losses = dispute.losses
    if lost != dispute.borne_minor:
        if dispute.borne_minor > 0:
            await undo_decision(conn, dispute, at, actor, now, rng)
            before = Money(dispute.borne_minor, dispute.currency)
            await record_entry(
                conn,
                loss_entry(
                    dispute.id,
                    losses,
                    dispute.psp_account_id,
                    before,
                    "reversed",
                    at,
                    actor,
                    now,
                    rng,
                ),
            )
        if lost > 0:
            losses += 1
            await record_entry(
                conn,
                loss_entry(
                    dispute.id,
                    losses,
                    dispute.psp_account_id,
                    Money(lost, dispute.currency),
                    "booked",
                    at,
                    actor,
                    now,
                    rng,
                ),
            )
    newest = events[-1]
    await conn.execute(
        """
        UPDATE dispute
        SET state = %(state)s, amount_minor = %(amount_minor)s, reason = %(reason)s,
            vendor_reason = %(vendor_reason)s, respond_by = %(respond_by)s,
            losses = %(losses)s, borne_minor = %(borne_minor)s, updated_at = %(now)s
        WHERE id = %(id)s
        """,
        {
            "state": state,
            "amount_minor": newest.amount_minor,
            "reason": newest.reason,
            "vendor_reason": newest.vendor_reason,
            "respond_by": newest.respond_by,
            "losses": losses,
            "borne_minor": lost,
            "now": now,
            "id": dispute.id,
        },
    )
    return LockedDispute(
        replace(
            dispute,
            state=state,
            amount_minor=newest.amount_minor,
            respond_by=newest.respond_by,
            losses=losses,
            borne_minor=lost,
        )
    )


# --- what it means for a refund -------------------------------------------------------


# `disputed`: one is open, and the PSP refunds nothing meanwhile. `taken_by_dispute`:
# the buyer has that money already, through their bank.
type RefundBlocker = Literal["disputed", "taken_by_dispute"]


@dataclass(frozen=True, kw_only=True)
class _Standing:
    state: DisputeStatus
    amount_minor: int


async def has_open_dispute(conn: Connection, attempt_id: PaymentAttemptId) -> bool:
    for each in await _standing(conn, attempt_id):
        if is_open(each.state):
            return True
    return False


async def _standing(conn: Connection, attempt_id: PaymentAttemptId) -> list[_Standing]:
    return await fetch_all(
        conn,
        "SELECT state, amount_minor FROM dispute WHERE attempt_id = %(attempt)s"
        " ORDER BY id",
        {"attempt": attempt_id},
        _Standing,
    )


async def refund_blocker(
    conn: Connection, attempt: Attempt, amount: Money
) -> RefundBlocker | None:
    """Why the attempt's disputes leave no room for a refund of `amount`, beside the
    refunds there are. The caller holds the attempt."""
    lost = 0
    for each in await _standing(conn, attempt.id):
        if is_open(each.state):
            return "disputed"
        if is_lost(each.state):
            lost += each.amount_minor
    if lost == 0:
        return None
    refunded = await one_value(
        conn,
        "SELECT coalesce(sum(amount_minor), 0)::bigint FROM refund"
        " WHERE attempt_id = %(attempt)s",
        {"attempt": attempt.id},
        int,
    )
    if refunded + lost + amount.amount_minor > attempt.amount.amount_minor:
        return "taken_by_dispute"
    return None
