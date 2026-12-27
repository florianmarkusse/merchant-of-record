"""Asking a PSP about disputes (docs/design-disputes.md §5): the effect consumers.

    start_dispute_listing ─▶ psp_disputes_due (scheduled, per polled account)
    psp_dispute_list ← psp_disputes_due: the disputes after the last one listed, each
                       a dispute_events_wanted
    psp_dispute_poll ← dispute_events_wanted, dispute_poll_due: fetch the dispute's
                       events into the PSP inbox

A dispute opens months after its payment, which nobody asks about any more: a polled
account hears of one only by the list. Both only read, so one repeated after a crash
needs no guard. They run at the account's settlement interval, as a dispute takes
weeks where a payment takes seconds.
"""

import random
from dataclasses import dataclass
from datetime import datetime

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale
from postgresql_kit.rows import has_row, one_row

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection
from mor.disputes.records import is_over
from mor.disputes.store import read_dispute
from mor.ids import ActorId, PspAccountId, PspDisputeId
from mor.messaging.facts import (
    DisputeEventsWantedV1,
    DisputePollDueV1,
    PspDisputesDueV1,
)
from mor.messaging.store import append_fact
from mor.payments.inbound import store_inbox
from mor.psp import registry
from mor.psp.accounts import read_psp_account
from mor.psp.port import (
    DisputeList,
    FetchResult,
    InboundMode,
    ListDisputesResult,
    Page,
    PspAccount,
    StatusMode,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


POLLER = Actor(ActorKind.SYSTEM, ActorId("psp_disputes"))


@dataclass(frozen=True)
class ListCall:
    account: PspAccount
    after: PspDisputeId | None


@dataclass(frozen=True)
class PollCall:
    account: PspAccount
    provider_dispute_id: PspDisputeId


async def _account(conn: Connection, account_id: PspAccountId) -> PspAccount:
    account = await read_psp_account(conn, account_id)
    assert account is not None, f"no psp account {account_id}"
    return account


# --- the list -----------------------------------------------------------------------


async def start_dispute_listing(
    conn: Connection,
    account_id: PspAccountId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> bool:
    """A polled account's first look, now; each look schedules the next. The cursor's
    insert is the guard, as in `mor.settlement.fetch`. False: it looks already, or the
    PSP tells us by itself. Never commits."""
    account = await _account(conn, account_id)
    match account.status_mode:
        case StatusMode.PUSH_FAT | StatusMode.PUSH_THIN:
            return False
        case StatusMode.POLL:
            pass
    started = await has_row(
        conn,
        """
        INSERT INTO psp_dispute_cursor (account_id, started_at)
        VALUES (%(account)s, %(now)s)
        ON CONFLICT (account_id) DO NOTHING RETURNING account_id
        """,
        {"account": account_id, "now": now},
    )
    if not started:
        return False
    due = PspDisputesDueV1(psp_account_id=account_id)
    await append_fact(conn, due, actor, now, rng)
    return True


@dataclass(frozen=True)
class _Cursor:
    last_listed: PspDisputeId | None


async def _lock_cursor(conn: Connection, account_id: PspAccountId) -> _Cursor:
    return await one_row(
        conn,
        "SELECT last_listed FROM psp_dispute_cursor WHERE account_id = %(account)s"
        " FOR UPDATE",
        {"account": account_id},
        _Cursor,
    )


async def prepare_list(
    conn: Connection, account_id: PspAccountId, now: datetime, rng: random.Random
) -> NoCall | ListCall:
    account = await _account(conn, account_id)
    cursor = await _lock_cursor(conn, account_id)
    return ListCall(account, cursor.last_listed)


async def fetch_list(
    http: httpx2.AsyncClient, environment: Environment, call: ListCall
) -> ListDisputesResult:
    return await registry.list_disputes(http, environment, call.account, call.after)


async def complete_list(
    conn: Connection,
    account_id: PspAccountId,
    call: ListCall,
    result: ListDisputesResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    await _lock_cursor(conn, account_id)
    match result:
        case DisputeList(disputes=disputes):
            pass
        case (
            Unavailable(detail=detail)
            | OutcomeUnknown(detail=detail)
            | UndecodableBody(detail=detail)
        ):
            return RetryLater(f"dispute list: {detail}")
    for theirs in disputes:
        wanted = DisputeEventsWantedV1(
            psp_account_id=account_id, provider_dispute_id=theirs
        )
        await append_fact(conn, wanted, POLLER, now, rng)
    if disputes:
        await conn.execute(
            "UPDATE psp_dispute_cursor SET last_listed = %(last)s"
            " WHERE account_id = %(account)s",
            {"last": disputes[-1], "account": account_id},
        )
    await append_fact(
        conn,
        PspDisputesDueV1(psp_account_id=account_id),
        POLLER,
        now,
        rng,
        deliver_at=now + call.account.settlement_interval,
    )
    return Done(Applied())


# --- one dispute ----------------------------------------------------------------------


async def _is_awaited(conn: Connection, due: DisputePollDueV1) -> bool:
    return not is_over((await read_dispute(conn, due.dispute_id)).state)


async def prepare_poll(
    conn: Connection,
    due: DisputePollDueV1 | DisputeEventsWantedV1,
    now: datetime,
    rng: random.Random,
) -> NoCall | PollCall:
    """Locks nothing: a fetch only reads at the PSP, and what it brings is decided on
    under the attempt's lock."""
    match due:
        case DisputePollDueV1():
            if not await _is_awaited(conn, due):
                return NoCall(Stale())
        case DisputeEventsWantedV1():
            pass
    return PollCall(await _account(conn, due.psp_account_id), due.provider_dispute_id)


async def fetch_page(
    http: httpx2.AsyncClient, environment: Environment, call: PollCall
) -> FetchResult:
    return await registry.fetch_dispute_events(
        http, environment, call.account, call.provider_dispute_id
    )


async def complete_poll(
    conn: Connection,
    due: DisputePollDueV1 | DisputeEventsWantedV1,
    call: PollCall,
    result: FetchResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """The page stored raw and decoded on the webhook's path. The schedule stops at the
    poll after the one that brought its end."""
    match result:
        case Page(body=body):
            await store_inbox(
                conn, call.account.id, InboundMode.POLL, body, None, now, rng
            )
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"dispute poll: {detail}")
    match due:
        case DisputePollDueV1():
            await append_fact(
                conn,
                due,
                POLLER,
                now,
                rng,
                deliver_at=now + call.account.settlement_interval,
            )
        case DisputeEventsWantedV1():
            pass
    return Done(Applied())
