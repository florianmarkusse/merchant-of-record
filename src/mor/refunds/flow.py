"""Asking the PSP for a refund (docs/design-refunds.md §3): the effect consumers.

    psp_refund_create ← refund_requested, refund_retried: the newest try
    psp_refund_poll   ← refund_poll_due, refund_events_wanted: fetch the refund's
                        events into the PSP inbox

After a `sent` try with no answer the account's `refund_guard` decides:
`vendor_constraint` sends again with the same key; `none` only looks the refund up,
and one the PSP does not show goes to a person.

Each is three steps, run by `mor.messaging.delivery.run_steps`, as in
`mor.payments.flow`.
"""

import random
from dataclasses import dataclass
from datetime import datetime

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId, PspRefundId, RefundId, RefundRequestId
from mor.messaging.facts import RefundEventsWantedV1, RefundPollDueV1
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.messaging.store import append_fact
from mor.payments.attempts import read_attempt
from mor.payments.inbound import store_inbox
from mor.psp import registry
from mor.psp.port import (
    FetchResult,
    FindRefundsResult,
    FoundRefunds,
    InboundMode,
    Page,
    ProviderRefund,
    PspAccount,
    RefundRefused,
    RefundRequest,
    RefundResult,
)
from mor.refunds.records import RefundState
from mor.refunds.store import (
    LockedRefund,
    RefundNews,
    RefundTry,
    apply_news,
    lock_refund,
    refund_account,
    settle_try,
    tries_of,
    try_named,
    unanswered,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


FLOW = Actor(ActorKind.SYSTEM, ActorId("refunds"))


# --- calls and answers --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class CreateCall:
    account: PspAccount
    request_id: RefundRequestId
    before: VendorRequestState  # the try's, before this call marked it sent
    request: RefundRequest


@dataclass(frozen=True)
class FindCall:
    """Guard `none` after an answer was lost: look only, never resend."""

    account: PspAccount
    request_id: RefundRequestId
    reference: str


@dataclass(frozen=True)
class CreateSent:
    call: CreateCall
    result: RefundResult


@dataclass(frozen=True)
class Looked:
    result: FindRefundsResult


@dataclass(frozen=True)
class PollCall:
    account: PspAccount
    provider_refund_id: PspRefundId


# --- the try's request ----------------------------------------------------------------


async def _mark_sent(conn: Connection, request_id: RefundRequestId) -> None:
    """The committed "we are about to ask" mark, before any call."""
    await conn.execute(
        "UPDATE refund_request SET state = %(sent)s, sends = sends + 1"
        " WHERE id = %(id)s",
        {"sent": VendorRequestState.SENT, "id": request_id},
    )


async def _unsend(conn: Connection, call: CreateCall) -> None:
    """The call did nothing, so the try stands as before it, and the retry sends it
    with the same key. One sent earlier without an answer may still have made a
    refund, whose news `unanswered` has to find it for."""
    await conn.execute(
        "UPDATE refund_request SET state = %(before)s WHERE id = %(id)s",
        {"before": call.before, "id": call.request_id},
    )


async def _finish(
    conn: Connection,
    request_id: RefundRequestId,
    state: VendorRequestState,
    now: datetime,
) -> None:
    await conn.execute(
        "UPDATE refund_request SET state = %(state)s, completed_at = %(now)s"
        " WHERE id = %(id)s",
        {"state": state, "now": now, "id": request_id},
    )


def _asked(tries: list[RefundTry], request_id: RefundRequestId) -> RefundTry:
    for tried in tries:
        if tried.id == request_id:
            return tried
    raise AssertionError(f"no refund request {request_id}")


def _news(shown: ProviderRefund, now: datetime) -> RefundNews:
    return RefundNews(
        provider_refund_id=shown.provider_refund_id,
        status=shown.status,
        amount=shown.amount,
        failure=shown.failure,
        moved_at=now,
    )


# --- psp_refund_create ------------------------------------------------------------


async def prepare_create(
    conn: Connection, refund_id: RefundId, now: datetime, rng: random.Random
) -> NoCall | CreateCall | FindCall:
    refund = await lock_refund(conn, refund_id)
    if refund.state != RefundState.REQUESTED:
        return NoCall(Stale())  # an event or an older try answered first
    newest = (await tries_of(conn, refund.id))[-1]
    account = await refund_account(conn, refund)
    match newest.state:
        case VendorRequestState.NOT_SENT:
            pass
        case VendorRequestState.SENT:
            match account.refund_guard:
                case DuplicateGuard.VENDOR_CONSTRAINT:
                    pass
                case DuplicateGuard.NONE:
                    return FindCall(account, newest.id, str(refund.id))
                case DuplicateGuard.COMPENSABLE:
                    raise AssertionError("a refund is never compensable")
        case VendorRequestState.SUCCEEDED | VendorRequestState.REFUSED:
            # An answer gives the try its outcome in the transaction that finishes
            # the request.
            raise AssertionError(f"refund {refund.id} requested, try {newest.state}")
    attempt = await read_attempt(conn, refund.attempt_id)
    assert attempt is not None and attempt.provider_payment_id is not None, refund.id
    await _mark_sent(conn, newest.id)
    return CreateCall(
        account=account,
        request_id=newest.id,
        before=newest.state,
        request=RefundRequest(
            reference=str(refund.id),
            provider_payment_id=attempt.provider_payment_id,
            amount=refund.amount,
            idempotency_key=newest.idempotency_key,
        ),
    )


async def send_create(
    http: httpx2.AsyncClient, environment: Environment, call: CreateCall | FindCall
) -> CreateSent | Looked:
    match call:
        case CreateCall(account=account, request=request):
            made = await registry.create_refund(http, environment, account, request)
            return CreateSent(call, made)
        case FindCall(account=account, reference=reference):
            found = await registry.find_refunds(http, environment, account, reference)
            return Looked(found)


async def complete_create(
    conn: Connection,
    refund_id: RefundId,
    call: CreateCall | FindCall,
    answer: CreateSent | Looked,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    refund = await lock_refund(conn, refund_id)
    match answer:
        case CreateSent(call=sent, result=result):
            return await _created(conn, refund, sent, result, now, rng)
        case Looked(result=result):
            return await _looked_up(
                conn, refund, call.account, call.request_id, result, now, rng
            )


async def _end_unmade(
    conn: Connection,
    refund: LockedRefund,
    account: PspAccount,
    tried: RefundTry,
    outcome: RefundState,
    detail: str,
    now: datetime,
    rng: random.Random,
) -> Done:
    """No refund came of the try, unless its news was here first."""
    if tried.outcome != RefundState.REQUESTED:
        return Done(Stale())
    await settle_try(conn, refund, account, tried, outcome, detail, now, FLOW, now, rng)
    return Done(Applied())


async def _created(
    conn: Connection,
    refund: LockedRefund,
    call: CreateCall,
    result: RefundResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    account = call.account
    request_id = call.request_id
    tries = await tries_of(conn, refund.id)
    tried = _asked(tries, request_id)
    match result:
        case ProviderRefund() as made:
            await _finish(conn, request_id, VendorRequestState.SUCCEEDED, now)
            named = try_named(tries, made.provider_refund_id)
            if named is not None and named.id != tried.id:
                # Its event came first and went to an older try without an answer:
                # it is one refund, and counts there.
                refund = (
                    await apply_news(
                        conn, refund, account, named, _news(made, now), FLOW, now, rng
                    )
                ).refund
                return await _end_unmade(
                    conn,
                    refund,
                    account,
                    tried,
                    RefundState.FAILED,
                    f"the PSP's refund of it counts as try {named.number}",
                    now,
                    rng,
                )
            applied = await apply_news(
                conn, refund, account, tried, _news(made, now), FLOW, now, rng
            )
            return Done(Stale() if applied.stale else Applied())
        case RefundRefused(reason=reason):
            await _finish(conn, request_id, VendorRequestState.REFUSED, now)
            return await _end_unmade(
                conn, refund, account, tried, RefundState.FAILED, reason, now, rng
            )
        case Unavailable(detail=detail):
            await _unsend(conn, call)
            return RetryLater(f"refund unavailable: {detail}")
        case OutcomeUnknown(detail=detail):
            return RetryLater(f"refund outcome unknown: {detail}")
        case UndecodableBody(detail=detail):
            return await _end_unmade(
                conn,
                refund,
                account,
                tried,
                RefundState.NEEDS_PERSON,
                f"refund answer: {detail}",
                now,
                rng,
            )


async def _looked_up(
    conn: Connection,
    refund: LockedRefund,
    account: PspAccount,
    request_id: RefundRequestId,
    result: FindRefundsResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """The PSP shows every try's refund, oldest first. Those we have no id of yet go
    to the tries without an answer, oldest first too."""
    tries = await tries_of(conn, refund.id)
    match result:
        case FoundRefunds(refunds=refunds):
            unknown: list[ProviderRefund] = []
            for shown in refunds:
                if try_named(tries, shown.provider_refund_id) is None:
                    unknown.append(shown)
            open_tries = unanswered(tries)
            detail = "refund answer lost; the PSP does not show it"
            if len(unknown) > len(open_tries):
                detail = "more refunds at the PSP than we asked for"
            else:
                for tried, shown in zip(open_tries, unknown, strict=False):
                    if tried.id == request_id:
                        await _finish(
                            conn, request_id, VendorRequestState.SUCCEEDED, now
                        )
                    applied = await apply_news(
                        conn, refund, account, tried, _news(shown, now), FLOW, now, rng
                    )
                    refund = applied.refund
            asked = _asked(await tries_of(conn, refund.id), request_id)
            if asked.provider_refund_id is not None:
                return Done(Applied())
            # Not shown proves nothing: it may still be on its way.
            return await _end_unmade(
                conn, refund, account, asked, RefundState.NEEDS_PERSON, detail, now, rng
            )
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"refund lookup: {detail}")
        case UndecodableBody(detail=detail):
            return await _end_unmade(
                conn,
                refund,
                account,
                _asked(tries, request_id),
                RefundState.NEEDS_PERSON,
                f"refund lookup: {detail}",
                now,
                rng,
            )


# --- psp_refund_poll --------------------------------------------------------------


async def _still_pending(conn: Connection, due: RefundPollDueV1) -> bool:
    named = try_named(await tries_of(conn, due.refund_id), due.provider_refund_id)
    return named is not None and named.outcome == RefundState.PENDING


async def prepare_poll(
    conn: Connection,
    due: RefundPollDueV1 | RefundEventsWantedV1,
    now: datetime,
    rng: random.Random,
) -> NoCall | PollCall:
    """A fetch only reads at the PSP. News is wanted in any state, as a refund that
    succeeded can still fail; the schedule stops once the try is not pending."""
    refund = await lock_refund(conn, due.refund_id)
    match due:
        case RefundPollDueV1():
            if not await _still_pending(conn, due):
                return NoCall(Stale())
        case RefundEventsWantedV1():
            pass
    return PollCall(await refund_account(conn, refund), due.provider_refund_id)


async def fetch_page(
    http: httpx2.AsyncClient, environment: Environment, call: PollCall
) -> FetchResult:
    return await registry.fetch_refund_events(
        http, environment, call.account, call.provider_refund_id
    )


async def complete_poll(
    conn: Connection,
    due: RefundPollDueV1 | RefundEventsWantedV1,
    call: PollCall,
    result: FetchResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """The page stored raw and decoded on the webhook's path; a scheduled poll then
    schedules the next while the try is pending."""
    await lock_refund(conn, due.refund_id)
    match result:
        case Page(body=body):
            await store_inbox(
                conn, call.account.id, InboundMode.POLL, body, None, now, rng
            )
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"refund poll: {detail}")
    match due:
        case RefundPollDueV1():
            if await _still_pending(conn, due):
                await append_fact(
                    conn,
                    due,
                    FLOW,
                    now,
                    rng,
                    deliver_at=now + call.account.poll_interval,
                )
        case RefundEventsWantedV1():
            pass
    return Done(Applied())
