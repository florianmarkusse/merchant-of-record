"""Paying a quote (docs/design-payments.md §4): the buyer's pay and
pay-another-way steps, and the effect consumers that talk to the PSP.

    pay (handler, session lock) ─▶ attempt `requested` + payment_attempt_created
    psp_payment_create  ─▶ action_required (the PSP's page or a QR)
                          | declined | the state the PSP reports
    psp_payment_capture ← payment_authorised: capture the attempt's amount
    psp_payment_cancel  ← payment_cancel_wanted: the buyer chose another way
    psp_payment_abandon ← payment_abandon_due: the buyer's time is up. Ask how the
                          payment stands, and cancel one that still waits
    psp_payment_poll    ← payment_poll_due, payment_events_wanted: fetch the
                          payment's events into the inbox

After a `sent` request with no answer the operation's guard decides:
`vendor_constraint` sends again with the same key; `none` only looks the
payment up, and a payment the PSP does not show goes to a person. A
cancel and a fetch move no money and are always safe to send again.

Each consumer is three steps, run by `mor.messaging.delivery.run_steps`:
`prepare_*` and `complete_*` in its transactions under the attempt's row
lock (they never commit), and the call between them with no transaction
open and no connection.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale
from psycopg.rows import class_row

from mor.audit import Actor
from mor.catalog.quantities import SoldOut, hold_goods, take
from mor.checkout.quotes import read_made_quote
from mor.checkout.records import SessionState, SoldLine
from mor.checkout.sessions import lock_session, read_address, set_session_state
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import (
    CheckoutSessionId,
    PaymentAttemptId,
    PspIdempotencyKey,
    PspPaymentId,
    PspRequestId,
    VariantId,
    new_uuid7,
)
from mor.merchants.records import KybState
from mor.merchants.store import kyb_state_for_pay
from mor.messaging.facts import (
    PaymentPollDueV1,
)
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.payments.attempts import (
    FLOW,
    Attempt,
    LockedAttempt,
    insert_attempt,
    lock_attempt,
    move,
    record_payment,
    session_attempts,
)
from mor.payments.inbound import store_inbox
from mor.payments.records import PspOperation
from mor.payments.transitions import OPEN_STATES, AttemptState, StaleEvent, after_event
from mor.psp import registry
from mor.psp.accounts import read_psp_account, route_for
from mor.psp.port import (
    AlreadyFinal,
    CancelResult,
    CaptureResult,
    CreateResult,
    Declined,
    FetchResult,
    FindResult,
    Found,
    InboundMode,
    NotCapturable,
    Page,
    PaymentMethod,
    PaymentRequest,
    PaymentStatus,
    ProviderPayment,
    PspAccount,
    PspEventKind,
    StatusMode,
)
from mor.storefront.store import may_be_paid
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


# --- the buyer's steps (handlers) -----------------------------------------


@dataclass(frozen=True)
class Paying:
    attempt_id: PaymentAttemptId


@dataclass(frozen=True)
class AlreadyPaying:
    """A double submit, or a payment already under way or done."""


@dataclass(frozen=True)
class NotPayable:
    reason: Literal[
        "no_session",
        "not_quoted",
        "session_over",
        "quote_lapsed",
        "unknown_option",
        "no_route",
        "unknown_method",
        "merchant_not_approved",
        "storefront_closed",
        "sold_out",
    ]


def wanted_of(lines: tuple[SoldLine, ...]) -> dict[VariantId, int]:
    """How many of each variant; none for lines of the API, which name none."""
    wanted: dict[VariantId, int] = {}
    for line in lines:
        if line.variant_id is not None:
            wanted[line.variant_id] = wanted.get(line.variant_id, 0) + line.quantity
    return wanted


async def pay(
    conn: Connection,
    session_id: CheckoutSessionId,
    option_key: str,
    method_text: str,
    return_url: str,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Paying | AlreadyPaying | NotPayable:
    """Under the session's lock: is this quote still payable? Then the
    attempt and the fact that starts it, and the session `paying`. Never
    commits; every refusal comes before the first write."""
    session = await lock_session(conn, session_id)
    if session is None:
        return NotPayable("no_session")
    if session.state in (SessionState.PAYING, SessionState.COMPLETED):
        return AlreadyPaying()
    if session.state != SessionState.QUOTED or session.quote_id is None:
        return NotPayable("not_quoted")
    if now >= session.expires_at:
        return NotPayable("session_over")
    # KYB, in every environment (docs/design-payments.md §6): held FOR
    # SHARE, so a suspension and this attempt cannot cross.
    if await kyb_state_for_pay(conn, session.merchant_id) != KybState.APPROVED:
        return NotPayable("merchant_not_approved")
    # Under the merchant's lock, which its last shop's leaving waits for.
    if session.storefront_id is not None:
        if not await may_be_paid(conn, session.storefront_id):
            return NotPayable("storefront_closed")
    quote = await read_made_quote(conn, session.quote_id)
    # The price held is a promise until `valid_until`, decided under the lock.
    if now >= quote.valid_until:
        return NotPayable("quote_lapsed")
    option_no: int | None = None
    for number, option in enumerate(quote.options):
        if option.key == option_key:
            option_no = number
    if option_no is None:
        return NotPayable("unknown_option")
    address = await read_address(conn, quote.address_id)
    assert address is not None
    routed = await route_for(conn, session.merchant_id, address.country, now)
    if routed is None:
        return NotPayable("no_route")
    method: PaymentMethod | None = None
    for offered in routed.account.methods:
        if offered.value == method_text:
            method = offered
    if method is None:
        return NotPayable("unknown_method")
    # Last, so that whoever is refused above held up no other buyer.
    takings = await hold_goods(conn, wanted_of(session.lines))
    if isinstance(takings, SoldOut):
        return NotPayable("sold_out")
    attempt_id = await insert_attempt(
        conn,
        session,
        quote.id,
        option_no,
        routed.account,
        routed.route_id,
        method,
        Money(quote.options[option_no].total_minor, quote.currency),
        return_url,
        actor,
        now,
        rng,
    )
    await take(conn, attempt_id, takings)
    await set_session_state(
        conn, session, SessionState.PAYING, session.address_id, session.quote_id
    )
    return Paying(attempt_id)


@dataclass(frozen=True)
class CancelAsked:
    pass


@dataclass(frozen=True)
class NotCancellable:
    """Nothing is waiting on the buyer: the attempt is still being made,
    or has an answer already. The page shows it as it is."""


async def pay_another_way(
    conn: Connection,
    session_id: CheckoutSessionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> CancelAsked | NotCancellable:
    """Under the open attempt's lock: only an attempt waiting on the buyer
    can be cancelled. The session stays `paying` until the PSP has
    answered, so switching methods can never charge twice. Never
    commits."""
    attempt_id: PaymentAttemptId | None = None
    for attempt in await session_attempts(conn, session_id):
        if attempt.state in OPEN_STATES:
            attempt_id = attempt.id
    if attempt_id is None:
        return NotCancellable()
    attempt = await lock_attempt(conn, attempt_id)
    if attempt.state != AttemptState.ACTION_REQUIRED:
        return NotCancellable()
    account = await _account(conn, attempt)
    await move(conn, attempt, AttemptState.CANCELLING, account, now, rng, actor=actor)
    return CancelAsked()


# --- calls: what prepare asks for, and call carries out -------------------


@dataclass(frozen=True)
class CreateCall:
    account: PspAccount
    request_id: PspRequestId
    request: PaymentRequest


@dataclass(frozen=True, kw_only=True)
class FindCall:
    """Guard `none` after an answer was lost: look only, never resend."""

    account: PspAccount
    request_id: PspRequestId
    reference: str
    operation: Literal[PspOperation.CREATE, PspOperation.CAPTURE]


@dataclass(frozen=True, kw_only=True)
class CaptureCall:
    account: PspAccount
    request_id: PspRequestId
    provider_payment_id: PspPaymentId
    amount: Money
    key: PspIdempotencyKey


@dataclass(frozen=True)
class CancelCall:
    account: PspAccount
    request_id: PspRequestId
    provider_payment_id: PspPaymentId


@dataclass(frozen=True)
class AbandonCall:
    account: PspAccount
    reference: str
    provider_payment_id: PspPaymentId


@dataclass(frozen=True)
class PollCall:
    account: PspAccount
    provider_payment_id: PspPaymentId


# --- what a create or a capture call did: sent it, or only looked ------------


@dataclass(frozen=True)
class CreateSent:
    """The create was sent; what the PSP said."""

    result: CreateResult


@dataclass(frozen=True)
class CaptureSent:
    """The capture was sent; what the PSP said."""

    result: CaptureResult


@dataclass(frozen=True)
class Looked:
    """Guard `none` after a lost answer: the payment looked up, nothing
    sent."""

    result: FindResult


async def _find(
    http: httpx2.AsyncClient, environment: Environment, find: FindCall
) -> Looked:
    found = await registry.find_payments(
        http, environment, find.account, find.reference
    )
    return Looked(found)


# --- requests -------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Request:
    id: PspRequestId
    number: int
    idempotency_key: PspIdempotencyKey
    state: VendorRequestState


async def _latest_request(
    conn: Connection, attempt_id: PaymentAttemptId, operation: PspOperation
) -> _Request | None:
    async with conn.cursor(row_factory=class_row(_Request)) as cur:
        await cur.execute(
            """
            SELECT id, number, idempotency_key, state FROM psp_request
            WHERE attempt_id = %(attempt_id)s AND operation = %(operation)s
            ORDER BY number DESC LIMIT 1
            """,
            {"attempt_id": attempt_id, "operation": operation},
        )
        return await cur.fetchone()


async def _new_request(
    conn: Connection,
    attempt_id: PaymentAttemptId,
    operation: PspOperation,
    number: int,
    now: datetime,
    rng: random.Random,
) -> _Request:
    request_id = PspRequestId(new_uuid7(now, rng))
    key = PspIdempotencyKey(f"pay:{attempt_id}:{operation}:{number}")
    await conn.execute(
        """
        INSERT INTO psp_request
          (id, attempt_id, operation, number, idempotency_key, state, created_at)
        VALUES (%(id)s, %(attempt_id)s, %(operation)s, %(number)s, %(idempotency_key)s,
                %(state)s, %(created_at)s)
        """,
        {
            "id": request_id,
            "attempt_id": attempt_id,
            "operation": operation,
            "number": number,
            "idempotency_key": key,
            "state": VendorRequestState.NOT_SENT,
            "created_at": now,
        },
    )
    return _Request(
        id=request_id,
        number=number,
        idempotency_key=key,
        state=VendorRequestState.NOT_SENT,
    )


async def _mark_sent(conn: Connection, request_id: PspRequestId) -> None:
    """The committed "we are about to ask" mark, before any call."""
    await conn.execute(
        "UPDATE psp_request SET state = %(sent)s, sends = sends + 1"
        " WHERE id = %(request_id)s",
        {"sent": VendorRequestState.SENT, "request_id": request_id},
    )


async def _finish_request(
    conn: Connection,
    request_id: PspRequestId,
    state: Literal[VendorRequestState.SUCCEEDED, VendorRequestState.REFUSED],
    now: datetime,
    result: str | None = None,
) -> None:
    await conn.execute(
        """
        UPDATE psp_request
        SET state = %(state)s, result = %(result)s, completed_at = %(now)s
        WHERE id = %(request_id)s
        """,
        {"state": state, "result": result, "now": now, "request_id": request_id},
    )


async def _unsend_request(conn: Connection, request_id: PspRequestId) -> None:
    """The PSP said the call did nothing (Unavailable): the request goes back
    to `not_sent`, and the retry sends it with the same key."""
    await conn.execute(
        "UPDATE psp_request SET state = %(not_sent)s WHERE id = %(request_id)s",
        {"not_sent": VendorRequestState.NOT_SENT, "request_id": request_id},
    )


async def _account(conn: Connection, attempt: Attempt) -> PspAccount:
    account = await read_psp_account(conn, attempt.psp_account_id)
    assert account is not None
    return account


# --- applying what the PSP says -------------------------------------------


def _event_kind(status: PaymentStatus) -> PspEventKind | None:
    match status:
        case PaymentStatus.REQUIRES_ACTION:
            return None
        case PaymentStatus.AUTHORISED:
            return PspEventKind.AUTHORISED
        case PaymentStatus.CAPTURED:
            return PspEventKind.CAPTURED
        case PaymentStatus.DECLINED:
            return PspEventKind.DECLINED
        case PaymentStatus.EXPIRED:
            return PspEventKind.EXPIRED
        case PaymentStatus.CANCELLED:
            return PspEventKind.CANCELLED


async def apply_payment(
    conn: Connection,
    attempt: LockedAttempt,
    account: PspAccount,
    psp_payment: ProviderPayment,
    now: datetime,
    rng: random.Random,
    reason: str | None = None,
) -> Done:
    """The payment as the PSP showed it in an answer, by the same table as
    its events: an answer and a webhook racing each other end alike. An answer
    about another payment than the attempt's goes to a person."""
    theirs = psp_payment.provider_payment_id
    if attempt.provider_payment_id not in (None, theirs):
        detail = f"the PSP answered with {theirs}, not {attempt.provider_payment_id}"
        return await _needs_person(conn, attempt, account, detail, now, rng)
    attempt = await record_payment(conn, attempt, theirs, psp_payment.action, now)
    kind = _event_kind(psp_payment.status)
    if kind is None:
        if attempt.state != AttemptState.REQUESTED:
            return Done(Stale())
        await move(conn, attempt, AttemptState.ACTION_REQUIRED, account, now, rng)
        return Done(Applied())
    target = after_event(attempt.state, kind)
    if isinstance(target, StaleEvent):
        return Done(Stale())
    await move(conn, attempt, target, account, now, rng, reason, psp_payment.amount)
    return Done(Applied())


async def _needs_person(
    conn: Connection,
    attempt: LockedAttempt,
    account: PspAccount,
    detail: str,
    now: datetime,
    rng: random.Random,
) -> Done:
    if attempt.state not in OPEN_STATES:
        return Done(Stale())
    await move(conn, attempt, AttemptState.NEEDS_PERSON, account, now, rng, detail)
    return Done(Applied())


# --- psp_payment_create ---------------------------------------------------


async def prepare_create(
    conn: Connection, attempt_id: PaymentAttemptId, now: datetime, rng: random.Random
) -> NoCall | CreateCall | FindCall:
    attempt = await lock_attempt(conn, attempt_id)
    if attempt.state != AttemptState.REQUESTED:
        return NoCall(Stale())  # an event or a lookup answered first
    account = await _account(conn, attempt)
    request = await _latest_request(conn, attempt.id, PspOperation.CREATE)
    if request is None:
        request = await _new_request(conn, attempt.id, PspOperation.CREATE, 1, now, rng)
    match request.state:
        case VendorRequestState.NOT_SENT:
            # New, or the PSP said an earlier send did nothing.
            pass
        case VendorRequestState.SENT:
            # Marked sent, no answer recorded: an earlier run died mid-call
            # or got no answer. Whether to send again is the PSP's promise.
            match account.create_guard:
                case DuplicateGuard.VENDOR_CONSTRAINT:
                    pass
                case DuplicateGuard.NONE:
                    return FindCall(
                        account=account,
                        request_id=request.id,
                        reference=str(attempt.id),
                        operation=PspOperation.CREATE,
                    )
                case DuplicateGuard.COMPENSABLE:
                    raise AssertionError("a payment is never compensable")
        case VendorRequestState.SUCCEEDED | VendorRequestState.REFUSED:
            # An answer moves the attempt past `requested` in the same
            # transaction that finishes the request.
            raise AssertionError(
                f"attempt {attempt.id} requested, create {request.state}"
            )
    await _mark_sent(conn, request.id)
    return CreateCall(
        account,
        request.id,
        PaymentRequest(
            reference=str(attempt.id),
            amount=attempt.amount,
            method=attempt.method,
            return_url=attempt.return_url,
            idempotency_key=request.idempotency_key,
        ),
    )


async def send_create(
    http: httpx2.AsyncClient, environment: Environment, call: CreateCall | FindCall
) -> CreateSent | Looked:
    match call:
        case CreateCall(account=account, request=request):
            created = await registry.create_payment(http, environment, account, request)
            return CreateSent(created)
        case FindCall():
            return await _find(http, environment, call)


async def complete_create(
    conn: Connection,
    attempt_id: PaymentAttemptId,
    call: CreateCall | FindCall,
    answer: CreateSent | Looked,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    attempt = await lock_attempt(conn, attempt_id)
    account = await _account(conn, attempt)
    match answer:
        case CreateSent(result=result):
            return await _created(
                conn, attempt, account, call.request_id, result, now, rng
            )
        case Looked(result=result):
            return await _create_looked_up(
                conn, attempt, account, call.request_id, result, now, rng
            )


async def _created(
    conn: Connection,
    attempt: LockedAttempt,
    account: PspAccount,
    request_id: PspRequestId,
    result: CreateResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    match result:
        case ProviderPayment() as payment:
            await _finish_request(conn, request_id, VendorRequestState.SUCCEEDED, now)
            return await apply_payment(conn, attempt, account, payment, now, rng)
        case Declined(payment=payment, reason=reason):
            await _finish_request(
                conn, request_id, VendorRequestState.REFUSED, now, reason
            )
            return await apply_payment(
                conn, attempt, account, payment, now, rng, reason
            )
        case Unavailable(detail=detail):
            await _unsend_request(conn, request_id)
            return RetryLater(f"create unavailable: {detail}")
        case OutcomeUnknown(detail=detail):
            return RetryLater(f"create outcome unknown: {detail}")
        case UndecodableBody(detail=detail):
            return await _needs_person(
                conn, attempt, account, f"create answer: {detail}", now, rng
            )


async def _create_looked_up(
    conn: Connection,
    attempt: LockedAttempt,
    account: PspAccount,
    request_id: PspRequestId,
    result: FindResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    match result:
        case Found(payments=payments):
            if len(payments) == 0:
                # Not found proves nothing: it may still be on its way. A
                # person decides; the request stays `sent`.
                return await _needs_person(
                    conn,
                    attempt,
                    account,
                    "create answer lost; the PSP does not show it",
                    now,
                    rng,
                )
            if len(payments) > 1:
                return await _needs_person(
                    conn, attempt, account, "several payments at the PSP", now, rng
                )
            await _finish_request(conn, request_id, VendorRequestState.SUCCEEDED, now)
            return await apply_payment(conn, attempt, account, payments[0], now, rng)
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"create lookup: {detail}")
        case UndecodableBody(detail=detail):
            return await _needs_person(
                conn, attempt, account, f"lookup answer: {detail}", now, rng
            )


# --- psp_payment_capture --------------------------------------------------


async def prepare_capture(
    conn: Connection, attempt_id: PaymentAttemptId, now: datetime, rng: random.Random
) -> NoCall | CaptureCall | FindCall:
    """Capture at once after authorisation (answer 3 of 19-Nov-2026), but
    never once the buyer chose another way."""
    attempt = await lock_attempt(conn, attempt_id)
    if attempt.state != AttemptState.AUTHORISED:
        return NoCall(Stale())
    assert attempt.provider_payment_id is not None
    account = await _account(conn, attempt)
    request = await _latest_request(conn, attempt.id, PspOperation.CAPTURE)
    if request is None:
        request = await _new_request(
            conn, attempt.id, PspOperation.CAPTURE, 1, now, rng
        )
    match request.state:
        case VendorRequestState.NOT_SENT:
            # New, or the PSP said an earlier send did nothing.
            pass
        case VendorRequestState.SENT:
            match account.capture_guard:
                case DuplicateGuard.VENDOR_CONSTRAINT:
                    pass
                case DuplicateGuard.NONE:
                    return FindCall(
                        account=account,
                        request_id=request.id,
                        reference=str(attempt.id),
                        operation=PspOperation.CAPTURE,
                    )
                case DuplicateGuard.COMPENSABLE:
                    raise AssertionError("a capture is never compensable")
        case VendorRequestState.SUCCEEDED | VendorRequestState.REFUSED:
            # An answer moves the attempt past `authorised` (or to a
            # person) in the same transaction that finishes the request.
            raise AssertionError(
                f"attempt {attempt.id} authorised, capture {request.state}"
            )
    await _mark_sent(conn, request.id)
    return CaptureCall(
        account=account,
        request_id=request.id,
        provider_payment_id=attempt.provider_payment_id,
        amount=attempt.amount,
        key=request.idempotency_key,
    )


async def send_capture(
    http: httpx2.AsyncClient, environment: Environment, call: CaptureCall | FindCall
) -> CaptureSent | Looked:
    match call:
        case CaptureCall(
            account=account, provider_payment_id=payment_id, amount=amount, key=key
        ):
            captured = await registry.capture(
                http, environment, account, payment_id, amount, key
            )
            return CaptureSent(captured)
        case FindCall():
            return await _find(http, environment, call)


async def complete_capture(
    conn: Connection,
    attempt_id: PaymentAttemptId,
    call: CaptureCall | FindCall,
    answer: CaptureSent | Looked,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    attempt = await lock_attempt(conn, attempt_id)
    account = await _account(conn, attempt)
    match answer:
        case CaptureSent(result=result):
            return await _captured(
                conn, attempt, account, call.request_id, result, now, rng
            )
        case Looked(result=result):
            return await _capture_looked_up(
                conn, attempt, account, call.request_id, result, now, rng
            )


async def _captured(
    conn: Connection,
    attempt: LockedAttempt,
    account: PspAccount,
    request_id: PspRequestId,
    result: CaptureResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    match result:
        case ProviderPayment() as payment:
            await _finish_request(conn, request_id, VendorRequestState.SUCCEEDED, now)
            return await apply_payment(conn, attempt, account, payment, now, rng)
        case NotCapturable(payment=payment):
            await _finish_request(conn, request_id, VendorRequestState.REFUSED, now)
            if payment.status == PaymentStatus.AUTHORISED:
                return await _needs_person(
                    conn, attempt, account, "capture refused", now, rng
                )
            return await apply_payment(conn, attempt, account, payment, now, rng)
        case Unavailable(detail=detail):
            await _unsend_request(conn, request_id)
            return RetryLater(f"capture unavailable: {detail}")
        case OutcomeUnknown(detail=detail):
            return RetryLater(f"capture outcome unknown: {detail}")
        case UndecodableBody(detail=detail):
            return await _needs_person(
                conn, attempt, account, f"capture answer: {detail}", now, rng
            )


async def _capture_looked_up(
    conn: Connection,
    attempt: LockedAttempt,
    account: PspAccount,
    request_id: PspRequestId,
    result: FindResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    match result:
        case Found(payments=payments):
            for psp_payment in payments:
                if psp_payment.provider_payment_id != attempt.provider_payment_id:
                    continue
                if psp_payment.status == PaymentStatus.AUTHORISED:
                    # Still authorised proves nothing: the capture may be on
                    # its way. A person decides.
                    return await _needs_person(
                        conn,
                        attempt,
                        account,
                        "capture answer lost; the PSP shows it authorised",
                        now,
                        rng,
                    )
                await _finish_request(
                    conn, request_id, VendorRequestState.SUCCEEDED, now
                )
                return await apply_payment(
                    conn, attempt, account, psp_payment, now, rng
                )
            return await _needs_person(
                conn, attempt, account, "the PSP does not show the payment", now, rng
            )
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"capture lookup: {detail}")
        case UndecodableBody(detail=detail):
            return await _needs_person(
                conn, attempt, account, f"lookup answer: {detail}", now, rng
            )


# --- psp_payment_cancel ---------------------------------------------------


async def prepare_cancel(
    conn: Connection, attempt_id: PaymentAttemptId, now: datetime, rng: random.Random
) -> NoCall | CancelCall:
    """A cancel moves no money and cancelling twice leaves it cancelled, so
    it is always sent again after a lost answer."""
    attempt = await lock_attempt(conn, attempt_id)
    if attempt.state != AttemptState.CANCELLING:
        return NoCall(Stale())
    assert attempt.provider_payment_id is not None
    account = await _account(conn, attempt)
    request = await _latest_request(conn, attempt.id, PspOperation.CANCEL)
    if request is None or request.state in (
        VendorRequestState.SUCCEEDED,
        VendorRequestState.REFUSED,
    ):
        number = 1 if request is None else request.number + 1
        request = await _new_request(
            conn, attempt.id, PspOperation.CANCEL, number, now, rng
        )
    await _mark_sent(conn, request.id)
    return CancelCall(account, request.id, attempt.provider_payment_id)


async def send_cancel(
    http: httpx2.AsyncClient, environment: Environment, call: CancelCall
) -> CancelResult:
    return await registry.cancel(
        http, environment, call.account, call.provider_payment_id
    )


async def complete_cancel(
    conn: Connection,
    attempt_id: PaymentAttemptId,
    cancel: CancelCall,
    result: CancelResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    attempt = await lock_attempt(conn, attempt_id)
    account = await _account(conn, attempt)
    match result:
        case ProviderPayment() as payment:
            await _finish_request(
                conn, cancel.request_id, VendorRequestState.SUCCEEDED, now
            )
            return await apply_payment(conn, attempt, account, payment, now, rng)
        case AlreadyFinal(payment=payment):
            # Too late: the payment ended another way, perhaps captured,
            # which is honoured.
            await _finish_request(
                conn, cancel.request_id, VendorRequestState.REFUSED, now
            )
            return await apply_payment(conn, attempt, account, payment, now, rng)
        case Unavailable(detail=detail):
            await _unsend_request(conn, cancel.request_id)
            return RetryLater(f"cancel unavailable: {detail}")
        case OutcomeUnknown(detail=detail):
            return RetryLater(f"cancel outcome unknown: {detail}")
        case UndecodableBody(detail=detail):
            return await _needs_person(
                conn, attempt, account, f"cancel answer: {detail}", now, rng
            )


# --- psp_payment_abandon --------------------------------------------------


async def prepare_abandon(
    conn: Connection, attempt_id: PaymentAttemptId, now: datetime, rng: random.Random
) -> NoCall | AbandonCall:
    """A look only reads at the PSP, so no request row and no guard."""
    attempt = await lock_attempt(conn, attempt_id)
    if attempt.state != AttemptState.ACTION_REQUIRED:
        return NoCall(Stale())
    assert attempt.provider_payment_id is not None
    return AbandonCall(
        await _account(conn, attempt), str(attempt.id), attempt.provider_payment_id
    )


async def ask_how_it_stands(
    http: httpx2.AsyncClient, environment: Environment, call: AbandonCall
) -> FindResult:
    return await registry.find_payments(http, environment, call.account, call.reference)


async def complete_abandon(
    conn: Connection,
    attempt_id: PaymentAttemptId,
    call: AbandonCall,
    result: FindResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """The PSP is asked before the cancel: its news that the buyer approved can be late
    or lost, and a cancel would undo an approval that is not captured yet. One that
    still waits for its buyer, or that the PSP does not show, is cancelled, and the
    answer to that decides."""
    attempt = await lock_attempt(conn, attempt_id)
    if attempt.state != AttemptState.ACTION_REQUIRED:
        return Done(Stale())
    match result:
        case Found(payments=payments):
            for found in payments:
                if (
                    found.provider_payment_id == call.provider_payment_id
                    and found.status != PaymentStatus.REQUIRES_ACTION
                ):
                    return await apply_payment(
                        conn, attempt, call.account, found, now, rng
                    )
            await move(conn, attempt, AttemptState.CANCELLING, call.account, now, rng)
            return Done(Applied())
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"abandon lookup: {detail}")
        case UndecodableBody(detail=detail):
            return await _needs_person(
                conn, attempt, call.account, f"lookup answer: {detail}", now, rng
            )


# --- psp_payment_poll and psp_payment_fetch ---------------------------------


async def prepare_poll(
    conn: Connection, attempt_id: PaymentAttemptId, now: datetime, rng: random.Random
) -> NoCall | PollCall:
    """`psp_payment_poll`: a fetch only reads at the PSP, so no request row and no
    guard. The schedule stops once the attempt has an end."""
    attempt = await lock_attempt(conn, attempt_id)
    if attempt.state not in OPEN_STATES or attempt.provider_payment_id is None:
        return NoCall(Stale())
    account = await _account(conn, attempt)
    return PollCall(account, attempt.provider_payment_id)


async def prepare_fetch(
    conn: Connection, attempt_id: PaymentAttemptId, now: datetime, rng: random.Random
) -> NoCall | PollCall:
    """`psp_payment_fetch`: the PSP says there is news, also of an attempt that ended
    without a capture, as it may have captured it after all
    (docs/design-refunds.md §5)."""
    attempt = await lock_attempt(conn, attempt_id)
    if attempt.provider_payment_id is None:
        return NoCall(Stale())
    match attempt.state:
        case (
            AttemptState.REQUESTED
            | AttemptState.ACTION_REQUIRED
            | AttemptState.AUTHORISED
            | AttemptState.CANCELLING
            | AttemptState.DECLINED
            | AttemptState.EXPIRED
            | AttemptState.CANCELLED
        ):
            return PollCall(await _account(conn, attempt), attempt.provider_payment_id)
        case (
            AttemptState.CAPTURED
            | AttemptState.CAPTURED_AGAIN
            | AttemptState.NEEDS_PERSON
        ):
            return NoCall(Stale())  # no news moves it (mor.payments.transitions)


async def fetch_events(
    http: httpx2.AsyncClient, environment: Environment, call: PollCall
) -> FetchResult:
    return await registry.fetch_events(
        http, environment, call.account, call.provider_payment_id
    )


async def complete_poll(
    conn: Connection,
    attempt_id: PaymentAttemptId,
    poll: PollCall,
    result: FetchResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """`psp_payment_poll`: the page stored, and the next poll scheduled
    while the account polls and the attempt is open. The page just stored
    is not applied yet, so an end in it is seen by the next poll, which
    then stops."""
    attempt = await lock_attempt(conn, attempt_id)
    stored = await _store_page(conn, poll, result, now, rng)
    if stored is not None:
        return stored
    if poll.account.status_mode == StatusMode.POLL and attempt.state in OPEN_STATES:
        await append_fact(
            conn,
            PaymentPollDueV1(payment_attempt_id=attempt.id),
            FLOW,
            now,
            rng,
            deliver_at=now + poll.account.poll_interval,
        )
    return Done(Applied())


async def complete_fetch(
    conn: Connection,
    attempt_id: PaymentAttemptId,
    poll: PollCall,
    result: FetchResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """`psp_payment_fetch` (a thin webhook, a settled line ahead of our books): the
    page stored; schedules nothing."""
    await lock_attempt(conn, attempt_id)
    stored = await _store_page(conn, poll, result, now, rng)
    if stored is not None:
        return stored
    return Done(Applied())


async def _store_page(
    conn: Connection,
    poll: PollCall,
    result: FetchResult,
    now: datetime,
    rng: random.Random,
) -> RetryLater | None:
    """Stored raw and decoded on the webhook's path; a failed fetch is
    retried."""
    match result:
        case Page(body=body):
            await store_inbox(
                conn, poll.account.id, InboundMode.POLL, body, None, now, rng
            )
            return None
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"poll: {detail}")
