"""Payment attempts in the database, and `move`: the one place an attempt
changes state, writing the fact that says so (docs/design-payments.md §4).
Every function runs under the caller's transaction and never commits;
`move` expects the attempt's row lock to be held."""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NewType

from postgresql_kit.rows import has_row
from psycopg.rows import class_row

from mor.audit import Actor, ActorKind
from mor.checkout.records import LockedSession
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CheckoutSessionId,
    PaymentAttemptId,
    PspAccountId,
    PspPaymentId,
    PspRouteId,
    QuoteId,
    new_uuid7,
)
from mor.messaging.facts import (
    Fact,
    PaymentAbandonDueV1,
    PaymentActionRequiredV1,
    PaymentAttemptCreatedV1,
    PaymentAuthorisedV1,
    PaymentCancelledV1,
    PaymentCancelWantedV1,
    PaymentCapturedAgainV1,
    PaymentCapturedV1,
    PaymentDeclinedV1,
    PaymentExpiredV1,
    PaymentNeedsPersonV1,
    PaymentPollDueV1,
)
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payments.transitions import AttemptState
from mor.psp.port import ActionKind, BuyerAction, PaymentMethod, PspAccount, StatusMode


FLOW = Actor(ActorKind.SYSTEM, ActorId("payments"))

# How long a buyer may take from pressing pay, on every checkout of ours, whoever sent
# it there: a page it left open holds what it would buy (docs/design-storefront.md §7).
TIME_TO_PAY = timedelta(minutes=30)


@dataclass(frozen=True, kw_only=True)
class Attempt:
    id: PaymentAttemptId
    session_id: CheckoutSessionId
    quote_id: QuoteId
    option_no: int
    psp_account_id: PspAccountId
    route_id: PspRouteId
    method: PaymentMethod
    amount: Money
    return_url: str
    state: AttemptState
    provider_payment_id: PspPaymentId | None
    action: BuyerAction | None
    ended_reason: str | None
    created_at: datetime


# A row read under its row lock (`SELECT … FOR UPDATE`), made only by
# the lock function: the functions that change the row take this type, so
# pyright refuses a read-then-write on a row read without its lock
# (docs/design-messaging.md §5). It says the row was locked when
# read, not that the transaction holding the lock is still open.
LockedAttempt = NewType("LockedAttempt", Attempt)


@dataclass(frozen=True, kw_only=True)
class _Row:
    id: PaymentAttemptId
    session_id: CheckoutSessionId
    quote_id: QuoteId
    option_no: int
    psp_account_id: PspAccountId
    route_id: PspRouteId
    method: PaymentMethod
    amount_minor: int
    currency: Currency
    return_url: str
    state: AttemptState
    provider_payment_id: PspPaymentId | None
    action_kind: ActionKind | None
    action_url: str | None
    action_expires_at: datetime | None
    action_fields_secret: str | None
    ended_reason: str | None
    created_at: datetime


def _attempt(row: _Row) -> Attempt:
    action: BuyerAction | None = None
    if row.action_url is not None:
        # A CHECK keeps the kind and the url set together.
        assert row.action_kind is not None
        action = BuyerAction(
            kind=row.action_kind,
            url=row.action_url,
            expires_at=row.action_expires_at,
            fields_secret=row.action_fields_secret,
        )
    return Attempt(
        id=row.id,
        session_id=row.session_id,
        quote_id=row.quote_id,
        option_no=row.option_no,
        psp_account_id=row.psp_account_id,
        route_id=row.route_id,
        method=row.method,
        amount=Money(row.amount_minor, row.currency),
        return_url=row.return_url,
        state=row.state,
        provider_payment_id=row.provider_payment_id,
        action=action,
        ended_reason=row.ended_reason,
        created_at=row.created_at,
    )


async def insert_attempt(
    conn: Connection,
    session: LockedSession,
    quote_id: QuoteId,
    option_no: int,
    account: PspAccount,
    route_id: PspRouteId,
    method: PaymentMethod,
    amount: Money,
    return_url: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> PaymentAttemptId:
    """A new attempt, `requested`, with the fact that starts the call. The
    one-open index refuses a second one for the session; the caller holds
    the session's lock, under which the next number is taken, and has
    checked."""
    attempt_id = PaymentAttemptId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO payment_attempt
          (id, session_id, number, quote_id, option_no, psp_account_id, route_id,
           method, amount_minor, currency, return_url, state, created_at,
           updated_at, actor_kind, actor_id)
        VALUES
          (%(id)s, %(session)s,
           (SELECT coalesce(max(number), 0) + 1 FROM payment_attempt
            WHERE session_id = %(session)s),
           %(quote)s, %(option_no)s, %(account)s, %(route)s, %(method)s,
           %(amount_minor)s, %(currency)s, %(return_url)s, 'requested', %(now)s,
           %(now)s, %(actor_kind)s, %(actor_id)s)
        """,
        {
            "id": attempt_id,
            "session": session.id,
            "quote": quote_id,
            "option_no": option_no,
            "account": account.id,
            "route": route_id,
            "method": method.value,
            "amount_minor": amount.amount_minor,
            "currency": amount.currency.value,
            "return_url": return_url,
            "now": now,
            "actor_kind": actor.kind.value,
            "actor_id": actor.id,
        },
    )
    await append_fact(
        conn,
        PaymentAttemptCreatedV1(
            payment_attempt_id=attempt_id, checkout_session_id=session.id
        ),
        actor,
        now,
        rng,
    )
    return attempt_id


_ATTEMPT_COLUMNS = """
id, session_id, quote_id, option_no, psp_account_id, route_id, method,
amount_minor, currency, return_url, state, provider_payment_id, action_kind,
action_url, action_expires_at, action_fields_secret, ended_reason,
created_at
"""


async def lock_attempt(conn: Connection, attempt_id: PaymentAttemptId) -> LockedAttempt:
    async with conn.cursor(row_factory=class_row(_Row)) as cur:
        await cur.execute(
            f"""
            SELECT {_ATTEMPT_COLUMNS}
            FROM payment_attempt WHERE id = %(attempt_id)s FOR UPDATE
            """,
            {"attempt_id": attempt_id},
        )
        row = await cur.fetchone()
    if row is None:
        raise LookupError(f"payment attempt {attempt_id} does not exist")
    return LockedAttempt(_attempt(row))


async def read_attempt(
    conn: Connection, attempt_id: PaymentAttemptId
) -> Attempt | None:
    """Without a lock: for a step that reads another aggregate's attempt."""
    async with conn.cursor(row_factory=class_row(_Row)) as cur:
        await cur.execute(
            f"""
            SELECT {_ATTEMPT_COLUMNS}
            FROM payment_attempt WHERE id = %(attempt_id)s
            """,
            {"attempt_id": attempt_id},
        )
        row = await cur.fetchone()
    return None if row is None else _attempt(row)


async def session_attempts(
    conn: Connection, session_id: CheckoutSessionId
) -> list[Attempt]:
    """Oldest first; the last is the newest."""
    async with conn.cursor(row_factory=class_row(_Row)) as cur:
        await cur.execute(
            f"""
            SELECT {_ATTEMPT_COLUMNS}
            FROM payment_attempt WHERE session_id = %(session)s ORDER BY number
            """,
            {"session": session_id},
        )
        rows = await cur.fetchall()
    found: list[Attempt] = []
    for row in rows:
        found.append(_attempt(row))
    return found


async def attempt_of_account(
    conn: Connection, account_id: PspAccountId, reference: str
) -> PaymentAttemptId | None:
    """Our attempt a PSP's reference names, if it is this account's."""
    try:
        attempt_id = PaymentAttemptId(uuid.UUID(reference))
    except ValueError:
        return None
    found = await has_row(
        conn,
        "SELECT id FROM payment_attempt"
        " WHERE id = %(attempt)s AND psp_account_id = %(account)s",
        {"attempt": attempt_id, "account": account_id},
    )
    return attempt_id if found else None


async def record_payment(
    conn: Connection,
    attempt: LockedAttempt,
    provider_payment_id: PspPaymentId,
    action: BuyerAction | None,
    now: datetime,
) -> LockedAttempt:
    """The PSP's id for the payment and what the buyer must do, kept as the
    PSP gave them. The id never changes once known."""
    if attempt.provider_payment_id not in (None, provider_payment_id):
        raise AssertionError(
            f"attempt {attempt.id} is {attempt.provider_payment_id} at the PSP,"
            f" not {provider_payment_id}"
        )
    keep = attempt.action if action is None else action
    await conn.execute(
        """
        UPDATE payment_attempt
        SET provider_payment_id = %(provider_payment_id)s, action_kind = %(kind)s,
            action_url = %(url)s,
            action_expires_at = %(expires_at)s, action_fields_secret =
                %(fields_secret)s, updated_at = %(now)s
        WHERE id = %(id)s
        """,
        {
            "provider_payment_id": provider_payment_id,
            "kind": None if keep is None else keep.kind,
            "url": None if keep is None else keep.url,
            "expires_at": None if keep is None else keep.expires_at,
            "fields_secret": None if keep is None else keep.fields_secret,
            "now": now,
            "id": attempt.id,
        },
    )
    return LockedAttempt(
        Attempt(
            id=attempt.id,
            session_id=attempt.session_id,
            quote_id=attempt.quote_id,
            option_no=attempt.option_no,
            psp_account_id=attempt.psp_account_id,
            route_id=attempt.route_id,
            method=attempt.method,
            amount=attempt.amount,
            return_url=attempt.return_url,
            state=attempt.state,
            provider_payment_id=provider_payment_id,
            action=keep,
            ended_reason=attempt.ended_reason,
            created_at=attempt.created_at,
        )
    )


async def _other_capture(conn: Connection, attempt: Attempt) -> bool:
    return await has_row(
        conn,
        """
        SELECT 1 FROM payment_attempt
        WHERE session_id = %(session)s AND state = 'captured' AND id <> %(attempt)s
        """,
        {"session": attempt.session_id, "attempt": attempt.id},
    )


async def move(
    conn: Connection,
    attempt: LockedAttempt,
    state: AttemptState,
    account: PspAccount,
    now: datetime,
    rng: random.Random,
    reason: str | None = None,
    captured: Money | None = None,
    actor: Actor = FLOW,
) -> AttemptState:
    """Set the attempt's state and write its fact. A capture of another amount
    than the attempt's is never booked: it goes to a person. A second capture in
    the session makes no order and is refunded. Returns the state set."""
    if state in (AttemptState.CAPTURED, AttemptState.CAPTURED_AGAIN):
        if captured is not None and captured != attempt.amount:
            state = AttemptState.NEEDS_PERSON
            reason = f"captured {captured}, expected {attempt.amount}"
        elif state == AttemptState.CAPTURED and await _other_capture(conn, attempt):
            state = AttemptState.CAPTURED_AGAIN
    await conn.execute(
        """
        UPDATE payment_attempt SET state = %(state)s, ended_reason = %(reason)s,
            updated_at = %(now)s
        WHERE id = %(id)s
        """,
        {"state": state.value, "reason": reason, "now": now, "id": attempt.id},
    )
    attempt_id = attempt.id
    session_id = attempt.session_id
    fact: Fact
    match state:
        case AttemptState.ACTION_REQUIRED:
            fact = PaymentActionRequiredV1(payment_attempt_id=attempt_id)
            await _schedule_polls(conn, attempt, account, now, rng)
            await append_fact(
                conn,
                PaymentAbandonDueV1(payment_attempt_id=attempt_id),
                FLOW,
                now,
                rng,
                deliver_at=max(now, attempt.created_at + TIME_TO_PAY),
            )
        case AttemptState.AUTHORISED:
            fact = PaymentAuthorisedV1(payment_attempt_id=attempt_id)
        case AttemptState.CAPTURED:
            fact = PaymentCapturedV1(
                payment_attempt_id=attempt_id, checkout_session_id=session_id
            )
        case AttemptState.DECLINED:
            fact = PaymentDeclinedV1(
                payment_attempt_id=attempt_id,
                checkout_session_id=session_id,
                reason=reason or "declined",
            )
        case AttemptState.EXPIRED:
            fact = PaymentExpiredV1(
                payment_attempt_id=attempt_id, checkout_session_id=session_id
            )
        case AttemptState.CANCELLED:
            fact = PaymentCancelledV1(
                payment_attempt_id=attempt_id, checkout_session_id=session_id
            )
        case AttemptState.NEEDS_PERSON:
            fact = PaymentNeedsPersonV1(
                payment_attempt_id=attempt_id,
                checkout_session_id=session_id,
                detail=reason or "",
            )
        case AttemptState.CAPTURED_AGAIN:
            fact = PaymentCapturedAgainV1(
                payment_attempt_id=attempt_id, checkout_session_id=session_id
            )
        case AttemptState.CANCELLING:
            fact = PaymentCancelWantedV1(payment_attempt_id=attempt_id)
        case AttemptState.REQUESTED:
            raise AssertionError("an attempt never returns to requested")
    await append_fact(conn, fact, actor, now, rng)
    return state


async def _schedule_polls(
    conn: Connection,
    attempt: Attempt,
    account: PspAccount,
    now: datetime,
    rng: random.Random,
) -> None:
    """Time only triggers: a poll account asks on its interval (one chain:
    each poll schedules the next), and a pushing account asks once when a
    QR's time is up, in case the PSP's news was lost. What the PSP then
    says decides."""
    if account.status_mode == StatusMode.POLL:
        await append_fact(
            conn,
            PaymentPollDueV1(payment_attempt_id=attempt.id),
            FLOW,
            now,
            rng,
            deliver_at=now + account.poll_interval,
        )
    elif attempt.action is not None and attempt.action.expires_at is not None:
        await append_fact(
            conn,
            PaymentPollDueV1(payment_attempt_id=attempt.id),
            FLOW,
            now,
            rng,
            deliver_at=attempt.action.expires_at,
        )
