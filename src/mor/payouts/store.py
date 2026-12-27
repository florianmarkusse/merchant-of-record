"""Payouts and their transfers in the database, and `settle_transfer`: the one place a
transfer's state changes, booking its money and writing the fact of what the payout
became (docs/design-payouts.md §6, §9). Every function runs under the caller's
transaction and never commits; what changes a payout takes it under its row lock."""

import random
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import NewType

from postgresql_kit.rows import fetch_all, maybe_value, one_row, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    MerchantId,
    MerchantPayoutDestinationId,
    MerchantPayoutId,
    MerchantPayoutRunId,
    PayoutInstructionId,
    RailAccountId,
    RailIdempotencyKey,
    RailTransferId,
    new_uuid7,
)
from mor.ledger.store import record_entry
from mor.messaging.facts import (
    Fact,
    MerchantPayoutFailedV1,
    MerchantPayoutPaidV1,
    MerchantPayoutReturnedV1,
    PayoutInstructionMadeV1,
    PayoutPollDueV1,
    RailMovementNamedV1,
)
from mor.messaging.guard import VendorRequestState
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.entries import transfer_entry
from mor.payouts.records import PayoutState
from mor.payouts.transfers import (
    StaleNews,
    TransferState,
    after_status,
    is_sent,
    payout_state,
)
from mor.rails.port import RailAccount, RailStatusMode, TransferStatus


@dataclass(frozen=True, kw_only=True)
class Payout:
    id: MerchantPayoutId
    run_id: MerchantPayoutRunId
    merchant_id: MerchantId
    destination_id: MerchantPayoutDestinationId  # when it was made up
    state: PayoutState
    amount: Money
    transfer_fee: Money


# Read FOR UPDATE, made only by `lock_payout` (docs/design-messaging.md §5).
LockedPayout = NewType("LockedPayout", Payout)


@dataclass(frozen=True, kw_only=True)
class _PayoutRow:
    id: MerchantPayoutId
    run_id: MerchantPayoutRunId
    merchant_id: MerchantId
    destination_id: MerchantPayoutDestinationId
    state: PayoutState
    amount_minor: int
    transfer_fee_minor: int
    currency: Currency


async def payout_merchant(
    conn: Connection, payout_id: MerchantPayoutId
) -> MerchantId | None:
    """Whose it is, which never changes."""
    found = await maybe_value(
        conn,
        "SELECT r.merchant_id FROM merchant_payout p"
        " JOIN merchant_payout_run r ON r.id = p.run_id WHERE p.id = %(payout)s",
        {"payout": payout_id},
        uuid.UUID,
    )
    return None if found is None else MerchantId(found)


async def lock_payout(conn: Connection, payout_id: MerchantPayoutId) -> LockedPayout:
    """Every caller holds an id that nothing deletes. After the merchant's lock, where
    both are taken."""
    row = await one_row(
        conn,
        """
        SELECT p.id, p.run_id, r.merchant_id, p.destination_id, p.state,
               p.amount_minor, p.transfer_fee_minor, p.currency
        FROM merchant_payout p JOIN merchant_payout_run r ON r.id = p.run_id
        WHERE p.id = %(payout)s
        FOR UPDATE OF p
        """,
        {"payout": payout_id},
        _PayoutRow,
    )
    return LockedPayout(
        Payout(
            id=row.id,
            run_id=row.run_id,
            merchant_id=row.merchant_id,
            destination_id=row.destination_id,
            state=row.state,
            amount=Money(row.amount_minor, row.currency),
            transfer_fee=Money(row.transfer_fee_minor, row.currency),
        )
    )


async def set_payout_state(
    conn: Connection, payout: LockedPayout, state: PayoutState, now: datetime
) -> LockedPayout:
    await conn.execute(
        "UPDATE merchant_payout SET state = %(state)s, updated_at = %(now)s"
        " WHERE id = %(id)s",
        {"state": state, "now": now, "id": payout.id},
    )
    return LockedPayout(replace(payout, state=state))


# --- its transfers -------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Instruction:
    """One transfer of a payout, read under the payout's lock."""

    id: PayoutInstructionId
    number: int  # from 1 per payout
    rail_account_id: RailAccountId
    idempotency_key: RailIdempotencyKey
    amount_minor: int
    currency: Currency
    request_state: VendorRequestState
    state: TransferState
    provider_transfer_id: RailTransferId | None
    updated_at: datetime


async def instructions_of(conn: Connection, payout: LockedPayout) -> list[Instruction]:
    return await fetch_all(
        conn,
        """
        SELECT id, number, rail_account_id, idempotency_key, amount_minor, currency,
               request_state, state, provider_transfer_id, updated_at
        FROM payout_instruction WHERE payout_id = %(payout)s ORDER BY number
        """,
        {"payout": payout.id},
        Instruction,
    )


async def instruction_of(
    conn: Connection, payout: LockedPayout, instruction_id: PayoutInstructionId
) -> Instruction:
    for instruction in await instructions_of(conn, payout):
        if instruction.id == instruction_id:
            return instruction
    raise AssertionError(f"payout {payout.id} has no transfer {instruction_id}")


async def _write_step(
    conn: Connection,
    instruction_id: PayoutInstructionId,
    state: TransferState,
    detail: str | None,
    actor: Actor,
    now: datetime,
) -> int:
    before = await one_value(
        conn,
        "SELECT count(*) FROM payout_instruction_step"
        " WHERE instruction_id = %(instruction)s",
        {"instruction": instruction_id},
        int,
    )
    await conn.execute(
        """
        INSERT INTO payout_instruction_step
          (instruction_id, number, state, detail, recorded_at, actor_kind, actor_id)
        VALUES (%(instruction)s, %(number)s, %(state)s, %(detail)s, %(now)s,
                %(actor_kind)s, %(actor_id)s)
        """,
        {
            "instruction": instruction_id,
            "number": before + 1,
            "state": state,
            "detail": detail,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    return before + 1


async def insert_instruction(
    conn: Connection,
    payout: LockedPayout,
    number: int,
    rail_account_id: RailAccountId,
    amount: Money,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    instruction_id = PayoutInstructionId(new_uuid7(now, rng))
    await conn.execute(
        """
        INSERT INTO payout_instruction
          (id, payout_id, number, rail_account_id, idempotency_key, amount_minor,
           currency, request_state, sends, state, created_at, updated_at)
        VALUES (%(id)s, %(payout)s, %(number)s, %(rail)s, %(key)s, %(amount)s,
                %(currency)s, %(request_state)s, 0, %(state)s, %(now)s, %(now)s)
        """,
        {
            "id": instruction_id,
            "payout": payout.id,
            "number": number,
            "rail": rail_account_id,
            "key": RailIdempotencyKey(f"payout:{payout.id}:{number}"),
            "amount": amount.amount_minor,
            "currency": amount.currency,
            "request_state": VendorRequestState.NOT_SENT,
            "state": TransferState.REQUESTED,
            "now": now,
        },
    )
    await _write_step(conn, instruction_id, TransferState.REQUESTED, None, actor, now)
    made = PayoutInstructionMadeV1(payout_id=payout.id, instruction_id=instruction_id)
    await append_fact(conn, made, actor, now, rng)


async def settle_transfer(
    conn: Connection,
    payout: LockedPayout,
    instruction: Instruction,
    state: TransferState,
    detail: str | None,
    moved_at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """The transfer's new state, with its money where that moved, and the state the
    payout has by all its transfers. `moved_at`: when the rail says it happened. The
    same state again only records why."""
    step = await _write_step(conn, instruction.id, state, detail, actor, now)
    if state == instruction.state:
        return
    await conn.execute(
        "UPDATE payout_instruction SET state = %(state)s, updated_at = %(now)s"
        " WHERE id = %(id)s",
        {"state": state, "now": now, "id": instruction.id},
    )
    if is_sent(state) != is_sent(instruction.state):
        await record_entry(
            conn,
            transfer_entry(
                payout.run_id,
                payout.merchant_id,
                instruction.id,
                step,
                Money(instruction.amount_minor, instruction.currency),
                sent=is_sent(state),
                moved_at=moved_at,
                actor=actor,
                now=now,
                rng=rng,
            ),
        )
    states: list[TransferState] = []
    for each in await instructions_of(conn, payout):
        states.append(each.state)
    became = payout_state(states)
    if became == payout.state:
        return
    await set_payout_state(conn, payout, became, now)
    fact: Fact
    match became:
        case PayoutState.INSTRUCTED:
            return  # one given up is on its way after all
        case PayoutState.PAID:
            fact = MerchantPayoutPaidV1(payout_id=payout.id)
        case PayoutState.FAILED:
            fact = MerchantPayoutFailedV1(payout_id=payout.id)
        case PayoutState.RETURNED:
            fact = MerchantPayoutReturnedV1(payout_id=payout.id)
        case (
            PayoutState.AWAITING_APPROVAL | PayoutState.FUNDING | PayoutState.WITHDRAWN
        ):
            raise AssertionError(f"payout {payout.id} was sent, and is {became}")
    await append_fact(conn, fact, actor, now, rng)


# --- what the rail says --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class TransferNews:
    """A transfer as the rail showed it, in an answer or an event."""

    provider_transfer_id: RailTransferId
    status: TransferStatus
    amount: Money
    failure: str | None
    moved_at: datetime


# A paid transfer can still come back, which a polled rail tells only when asked.
RETURNS_LOOKED_FOR = timedelta(days=30)
RETURNS_INTERVAL = timedelta(days=1)


def poll_wait(account: RailAccount, state: TransferState) -> timedelta:
    return RETURNS_INTERVAL if state == TransferState.PAID else account.poll_interval


async def schedule_poll(
    conn: Connection,
    payout_id: MerchantPayoutId,
    instruction_id: PayoutInstructionId,
    state: TransferState,
    at: datetime,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    due = PayoutPollDueV1(
        payout_id=payout_id, instruction_id=instruction_id, state=state
    )
    await append_fact(conn, due, actor, now, rng, deliver_at=at)


async def apply_news(
    conn: Connection,
    payout: LockedPayout,
    instruction: Instruction,
    account: RailAccount,
    news: TransferNews,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> bool:
    """By the one table, so an answer and a webhook racing each other end alike. False:
    it was stale. What does not fit the transfer is for a person: a second transfer
    under our reference is recorded, and another amount stops it."""
    known = instruction.provider_transfer_id
    if known is None:
        await conn.execute(
            "UPDATE payout_instruction SET provider_transfer_id = %(theirs)s"
            " WHERE id = %(id)s",
            {"theirs": news.provider_transfer_id, "id": instruction.id},
        )
        named = RailMovementNamedV1(
            rail_account_id=account.id, currency=instruction.currency
        )
        await append_fact(conn, named, actor, now, rng)
    elif known != news.provider_transfer_id:
        detail = f"the rail shows a second transfer: {news.provider_transfer_id}"
        await settle_transfer(
            conn, payout, instruction, instruction.state, detail, now, actor, now, rng
        )
        return True
    state = after_status(instruction.state, news.status)
    if isinstance(state, StaleNews):
        return False
    detail = news.failure
    if news.amount != Money(instruction.amount_minor, instruction.currency):
        state = TransferState.NEEDS_PERSON
        detail = f"the rail shows {news.amount}, and that it is {news.status}"
    await settle_transfer(
        conn, payout, instruction, state, detail, news.moved_at, actor, now, rng
    )
    match account.status_mode:
        case RailStatusMode.PUSH:
            pass
        case RailStatusMode.POLL:
            if state in (TransferState.PENDING, TransferState.PAID):
                at = now + poll_wait(account, state)
                await schedule_poll(
                    conn, payout.id, instruction.id, state, at, actor, now, rng
                )
    return True
