"""Refunds in the database, and `settle_try`: the one place a try's outcome changes,
booking its money and writing the fact of what the refund became
(docs/design-refunds.md §3, §5). Every function runs under the caller's transaction
and never commits; what changes a refund takes it under its row lock."""

import random
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import NewType

from postgresql_kit.rows import fetch_all, maybe_value, one_row

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    OrderId,
    PaymentAttemptId,
    PspAccountId,
    PspIdempotencyKey,
    PspRefundId,
    RefundId,
    RefundRequestId,
    new_uuid7,
)
from mor.ledger.store import record_entry
from mor.messaging.facts import (
    Fact,
    RefundFailedV1,
    RefundNeedsPersonV1,
    RefundPollDueV1,
    RefundRetriedV1,
    RefundSucceededV1,
    RefundTryEndedV1,
)
from mor.messaging.guard import VendorRequestState
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.psp.accounts import read_psp_account
from mor.psp.port import PspAccount, RefundStatus, StatusMode
from mor.refunds.amounts import RefundPart, Share
from mor.refunds.entries import paid_entry, returned_entry
from mor.refunds.records import (
    RefundBearer,
    RefundReason,
    RefundState,
    StaleNews,
    after_status,
    refund_state,
)


@dataclass(frozen=True, kw_only=True)
class Refund:
    id: RefundId
    attempt_id: PaymentAttemptId
    order_id: OrderId | None
    number: int
    reason: RefundReason
    bearer: RefundBearer | None
    amount: Money
    state: RefundState


# Read FOR UPDATE, made only by `lock_refund` (docs/design-messaging.md §5).
LockedRefund = NewType("LockedRefund", Refund)


@dataclass(frozen=True, kw_only=True)
class _RefundRow:
    id: RefundId
    attempt_id: PaymentAttemptId
    order_id: OrderId | None
    number: int
    reason: RefundReason
    bearer: RefundBearer | None
    amount_minor: int
    currency: Currency
    state: RefundState


def _refund(row: _RefundRow) -> Refund:
    return Refund(
        id=row.id,
        attempt_id=row.attempt_id,
        order_id=row.order_id,
        number=row.number,
        reason=row.reason,
        bearer=row.bearer,
        amount=Money(row.amount_minor, row.currency),
        state=row.state,
    )


async def lock_refund(conn: Connection, refund_id: RefundId) -> LockedRefund:
    """Every caller holds an id a fact named, which nothing deletes."""
    row = await one_row(
        conn,
        """
        SELECT id, attempt_id, order_id, number, reason, bearer, amount_minor,
               currency, state
        FROM refund WHERE id = %(refund)s FOR UPDATE
        """,
        {"refund": refund_id},
        _RefundRow,
    )
    return LockedRefund(_refund(row))


async def refund_of_account(
    conn: Connection, account_id: PspAccountId, reference: str
) -> RefundId | None:
    """Our refund a PSP's reference names, if it is this account's."""
    try:
        refund_id = RefundId(uuid.UUID(reference))
    except ValueError:
        return None
    found = await maybe_value(
        conn,
        """
        SELECT r.id FROM refund r JOIN payment_attempt a ON a.id = r.attempt_id
        WHERE r.id = %(refund)s AND a.psp_account_id = %(account)s
        """,
        {"refund": refund_id, "account": account_id},
        uuid.UUID,
    )
    return None if found is None else refund_id


async def refund_order(conn: Connection, refund_id: RefundId) -> OrderId | None:
    """The order it refunds, which never changes; none for a second capture."""
    found = await maybe_value(
        conn,
        "SELECT order_id FROM refund WHERE id = %(refund)s",
        {"refund": refund_id},
        uuid.UUID,
    )
    return None if found is None else OrderId(found)


async def refund_account(conn: Connection, refund: Refund) -> PspAccount:
    """The account that took the payment, which its refund always goes through."""
    account_id = await maybe_value(
        conn,
        "SELECT psp_account_id FROM payment_attempt WHERE id = %(attempt)s",
        {"attempt": refund.attempt_id},
        uuid.UUID,
    )
    assert account_id is not None, refund.id  # its foreign key
    account = await read_psp_account(conn, PspAccountId(account_id))
    assert account is not None, refund.id
    return account


@dataclass(frozen=True, kw_only=True)
class _PartRow:
    line_no: int | None
    quantity: int | None
    goods_minor: int
    fees_minor: int
    conversion_fee_minor: int
    shipping_minor: int
    duty_paid_fee_minor: int
    border_minor: int
    tax_minor: int


async def parts_of(conn: Connection, refund_id: RefundId) -> tuple[RefundPart, ...]:
    """What it gives back of each order line, then of what belongs to none."""
    rows = await fetch_all(
        conn,
        """
        SELECT line_no, quantity, goods_minor, fees_minor, conversion_fee_minor,
               shipping_minor, duty_paid_fee_minor, border_minor, tax_minor
        FROM refund_line WHERE refund_id = %(refund)s ORDER BY line_no
        """,
        {"refund": refund_id},
        _PartRow,
    )
    parts: list[RefundPart] = []
    for row in rows:
        parts.append(
            RefundPart(
                line=row.line_no,
                units=row.quantity,
                share=Share(
                    goods=row.goods_minor,
                    fees=row.fees_minor,
                    conversion_fee=row.conversion_fee_minor,
                    shipping=row.shipping_minor,
                    duty_paid_fee=row.duty_paid_fee_minor,
                    border=row.border_minor,
                    tax=row.tax_minor,
                ),
            )
        )
    return tuple(parts)


# --- the tries --------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RefundTry:
    """One `refund_request`."""

    id: RefundRequestId
    number: int
    idempotency_key: PspIdempotencyKey
    state: VendorRequestState
    outcome: RefundState
    provider_refund_id: PspRefundId | None


async def tries_of(conn: Connection, refund_id: RefundId) -> list[RefundTry]:
    """Oldest first; the last is the newest. A refund has one from the start."""
    return await fetch_all(
        conn,
        """
        SELECT id, number, idempotency_key, state, outcome, provider_refund_id
        FROM refund_request WHERE refund_id = %(refund)s ORDER BY number
        """,
        {"refund": refund_id},
        RefundTry,
    )


async def insert_try(
    conn: Connection,
    refund_id: RefundId,
    number: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    await conn.execute(
        """
        INSERT INTO refund_request
          (id, refund_id, number, idempotency_key, state, sends, outcome,
           actor_kind, actor_id, created_at)
        VALUES (%(id)s, %(refund)s, %(number)s, %(key)s, %(state)s, 0, %(outcome)s,
                %(actor_kind)s, %(actor_id)s, %(now)s)
        """,
        {
            "id": RefundRequestId(new_uuid7(now, rng)),
            "refund": refund_id,
            "number": number,
            "key": PspIdempotencyKey(f"refund:{refund_id}:{number}"),
            "state": VendorRequestState.NOT_SENT,
            "outcome": RefundState.REQUESTED,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
        },
    )


async def set_state(
    conn: Connection, refund: LockedRefund, state: RefundState, now: datetime
) -> LockedRefund:
    await conn.execute(
        "UPDATE refund SET state = %(state)s, updated_at = %(now)s WHERE id = %(id)s",
        {"state": state, "now": now, "id": refund.id},
    )
    return LockedRefund(replace(refund, state=state))


async def settle_try(
    conn: Connection,
    refund: LockedRefund,
    account: PspAccount,
    tried: RefundTry,
    outcome: RefundState,
    detail: str | None,
    moved_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> LockedRefund:
    """The try's new outcome with its money, booked once per try, and the state the
    refund has by all its tries. `moved_at`: when the PSP says it happened. The
    refund's own fact says what became of it; the try's comes even when another try
    leaves the refund as it was, as a settled line waits for that one try."""
    await conn.execute(
        "UPDATE refund_request SET outcome = %(outcome)s, detail = %(detail)s"
        " WHERE id = %(id)s",
        {"outcome": outcome, "detail": detail, "id": tried.id},
    )
    if outcome == RefundState.SUCCEEDED:
        await record_entry(
            conn,
            paid_entry(
                refund.id,
                tried.number,
                account.id,
                refund.amount,
                moved_at,
                actor,
                now,
                rng,
            ),
        )
    elif tried.outcome == RefundState.SUCCEEDED:
        await record_entry(
            conn,
            returned_entry(
                refund.id,
                tried.number,
                account.id,
                refund.amount,
                moved_at,
                actor,
                now,
                rng,
            ),
        )
    if outcome != RefundState.PENDING:
        await append_fact(
            conn,
            RefundTryEndedV1(
                refund_id=refund.id,
                payment_attempt_id=refund.attempt_id,
                number=tried.number,
            ),
            actor,
            now,
            rng,
        )
    outcomes: list[RefundState] = []
    for each in await tries_of(conn, refund.id):
        outcomes.append(each.outcome)
    state = refund_state(outcomes)
    if state == refund.state:
        return refund
    moved = await set_state(conn, refund, state, now)
    fact: Fact
    match state:
        case RefundState.PENDING:
            return moved  # what waits is the poll or the PSP's webhook
        case RefundState.REQUESTED:
            # An older try that had stood in for the newest failed: it goes out now.
            fact = RefundRetriedV1(
                refund_id=refund.id, payment_attempt_id=refund.attempt_id
            )
        case RefundState.SUCCEEDED:
            fact = RefundSucceededV1(
                refund_id=refund.id, payment_attempt_id=refund.attempt_id
            )
        case RefundState.FAILED:
            fact = RefundFailedV1(
                refund_id=refund.id,
                payment_attempt_id=refund.attempt_id,
                detail=detail or "",
            )
        case RefundState.NEEDS_PERSON:
            fact = RefundNeedsPersonV1(
                refund_id=refund.id,
                payment_attempt_id=refund.attempt_id,
                detail=detail or "",
            )
    await append_fact(conn, fact, actor, now, rng)
    return moved


# --- what the PSP says ------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RefundNews:
    """A refund as the PSP showed it, in an answer or an event."""

    provider_refund_id: PspRefundId
    status: RefundStatus
    amount: Money
    failure: str | None
    moved_at: datetime


def unanswered(tries: list[RefundTry]) -> list[RefundTry]:
    """The tries that may have made a refund we have no id of, oldest first."""
    found: list[RefundTry] = []
    for tried in tries:
        if (
            tried.provider_refund_id is None
            and tried.state == VendorRequestState.SENT
            and tried.outcome in (RefundState.REQUESTED, RefundState.NEEDS_PERSON)
        ):
            found.append(tried)
    return found


def try_named(
    tries: list[RefundTry], provider_refund_id: PspRefundId
) -> RefundTry | None:
    for tried in tries:
        if tried.provider_refund_id == provider_refund_id:
            return tried
    return None


@dataclass(frozen=True)
class NewsApplied:
    refund: LockedRefund
    stale: bool


async def apply_news(
    conn: Connection,
    refund: LockedRefund,
    account: PspAccount,
    tried: RefundTry,
    news: RefundNews,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> NewsApplied:
    """By the one table, so an answer and a webhook racing each other end alike. The
    PSP's id never changes once known."""
    if tried.provider_refund_id is None:
        await conn.execute(
            "UPDATE refund_request SET provider_refund_id = %(theirs)s"
            " WHERE id = %(id)s",
            {"theirs": news.provider_refund_id, "id": tried.id},
        )
    elif tried.provider_refund_id != news.provider_refund_id:
        raise AssertionError(
            f"try {tried.number} of refund {refund.id} is {tried.provider_refund_id}"
            f" at the PSP, not {news.provider_refund_id}"
        )
    outcome = after_status(tried.outcome, news.status)
    if isinstance(outcome, StaleNews):
        return NewsApplied(refund, stale=True)
    detail = news.failure
    if news.amount != refund.amount and tried.outcome != RefundState.SUCCEEDED:
        outcome = RefundState.NEEDS_PERSON
        detail = f"the PSP refunded {news.amount}, asked for {refund.amount}"
    moved = await settle_try(
        conn, refund, account, tried, outcome, detail, news.moved_at, actor, now, rng
    )
    if outcome == RefundState.PENDING and account.status_mode == StatusMode.POLL:
        await append_fact(
            conn,
            RefundPollDueV1(
                refund_id=refund.id, provider_refund_id=news.provider_refund_id
            ),
            actor,
            now,
            rng,
            deliver_at=now + account.poll_interval,
        )
    return NewsApplied(moved, stale=False)
