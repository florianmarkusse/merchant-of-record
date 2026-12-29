"""Sending a payout's transfers through its rail (docs/design-payouts.md §9): the effect
consumers.

    rail_transfer_create ← payout_instruction_made, payout_instruction_doubted,
                           bank_showed_transfer
    rail_transfer_poll   ← payout_poll_due: fetch the transfer into the rail's inbox

After a `sent` transfer without an answer the account's `transfer_guard` decides:
`vendor_constraint` sends again with the same key; `none` only looks it up, and one the
rail does not show goes to a person. It is never sent again. A person may have a
transfer looked up later too: whatever the rail then says is a step of the transfer.

Each is three steps, run by `mor.messaging.delivery.run_steps`.
"""

import random
from dataclasses import dataclass, field
from datetime import datetime

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale
from postgresql_kit.rows import one_row

from mor.audit import Actor, ActorKind
from mor.bank.port import BankSide
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    MerchantPayoutDestinationId,
    PayoutInstructionId,
    RailTransferId,
)
from mor.messaging.facts import (
    BankShowedTransferV1,
    PayoutInstructionDoubtedV1,
    PayoutInstructionMadeV1,
    PayoutPollDueV1,
)
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.money.amount import Money
from mor.payouts.inbound import store_inbox
from mor.payouts.records import PayoutMethod
from mor.payouts.settings import account_number_place
from mor.payouts.store import (
    RETURNS_LOOKED_FOR,
    Instruction,
    LockedPayout,
    TransferNews,
    apply_news,
    instruction_of,
    lock_payout,
    poll_wait,
    schedule_poll,
    settle_transfer,
)
from mor.payouts.transfers import TransferState, can_look_again
from mor.rails import registry
from mor.rails.accounts import read_rail_account
from mor.rails.port import (
    FindTransfersResult,
    FoundTransfers,
    RailAccount,
    RailStatusMode,
    RailTransfer,
    TransferPage,
    TransferPageResult,
    TransferRefused,
    TransferRequest,
    TransferResult,
)
from mor.sealed import SecretKeys, unseal
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


SENDER = Actor(ActorKind.SYSTEM, ActorId("rail_transfer_create"))
POLLER = Actor(ActorKind.SYSTEM, ActorId("rail_transfer_poll"))


@dataclass(frozen=True)
class Sending:
    fact: PayoutInstructionMadeV1 | PayoutInstructionDoubtedV1 | BankShowedTransferV1
    secret_keys: SecretKeys = field(repr=False)


@dataclass(frozen=True)
class CreateCall:
    account: RailAccount
    before: VendorRequestState  # the transfer's, before this call marked it sent
    request: TransferRequest


@dataclass(frozen=True)
class FindCall:
    """Look only, never send."""

    account: RailAccount
    reference: str


@dataclass(frozen=True)
class CreateSent:
    call: CreateCall
    result: TransferResult


@dataclass(frozen=True)
class Looked:
    result: FindTransfersResult


async def _rail_account(conn: Connection, instruction: Instruction) -> RailAccount:
    account = await read_rail_account(conn, instruction.rail_account_id)
    assert account is not None, instruction.id  # its foreign key
    return account


async def _set_request(
    conn: Connection, instruction_id: PayoutInstructionId, state: VendorRequestState
) -> None:
    await conn.execute(
        "UPDATE payout_instruction SET request_state = %(state)s WHERE id = %(id)s",
        {"state": state, "id": instruction_id},
    )


async def _mark_sent(conn: Connection, instruction_id: PayoutInstructionId) -> None:
    """The committed "we are about to send" mark, before any call."""
    await conn.execute(
        "UPDATE payout_instruction SET request_state = %(sent)s, sends = sends + 1"
        " WHERE id = %(id)s",
        {"sent": VendorRequestState.SENT, "id": instruction_id},
    )


@dataclass(frozen=True, kw_only=True)
class _Where:
    destination_id: MerchantPayoutDestinationId
    holder: str
    bank: str
    account_number: bytes = field(repr=False)
    sealed_with: int
    method: PayoutMethod


async def _request(
    conn: Connection,
    payout: LockedPayout,
    instruction: Instruction,
    secret_keys: SecretKeys,
) -> TransferRequest:
    """To the account that was in force when it was approved."""
    where = await one_row(
        conn,
        """
        SELECT d.id AS destination_id, d.holder, d.bank, d.account_number,
               d.sealed_with,
               (SELECT c.method FROM payout_currency c
                WHERE c.currency = d.currency ORDER BY c.number DESC LIMIT 1) AS method
        FROM merchant_payout_decision a
        JOIN merchant_payout_destination d ON d.id = a.destination_id
        WHERE a.payout_id = %(payout)s
        """,
        {"payout": payout.id},
        _Where,
    )
    return TransferRequest(
        reference=str(instruction.id),
        amount=Money(instruction.amount_minor, instruction.currency),
        method=where.method,
        holder=where.holder,
        bank=where.bank,
        account_number=unseal(
            secret_keys,
            account_number_place(where.destination_id),
            where.account_number,
            where.sealed_with,
        ),
        idempotency_key=instruction.idempotency_key,
    )


# --- rail_transfer_create ------------------------------------------------------------


def _news_from_bank(state: TransferState, side: BankSide) -> bool:
    """Whether what our bank showed is more than we knew of the transfer. One not
    answered yet is asked for by its own fact."""
    match side:
        case BankSide.OUT:
            return state in (TransferState.NEEDS_PERSON, TransferState.GIVEN_UP)
        case BankSide.IN:
            return state not in (
                TransferState.REQUESTED,
                TransferState.FAILED,
                TransferState.RETURNED,
            )


async def prepare_create(
    conn: Connection, sending: Sending, now: datetime, rng: random.Random
) -> NoCall | CreateCall | FindCall:
    fact = sending.fact
    payout = await lock_payout(conn, fact.payout_id)
    instruction = await instruction_of(conn, payout, fact.instruction_id)
    account = await _rail_account(conn, instruction)
    find = FindCall(account, str(instruction.id))
    match fact:
        case PayoutInstructionDoubtedV1():
            if not can_look_again(instruction.state):
                return NoCall(Stale())
            return find
        case BankShowedTransferV1(side=side):
            if not _news_from_bank(instruction.state, side):
                return NoCall(Stale())
            return find
        case PayoutInstructionMadeV1():
            if instruction.state != TransferState.REQUESTED:
                return NoCall(Stale())  # an event answered first
    match instruction.request_state:
        case VendorRequestState.NOT_SENT:
            pass
        case VendorRequestState.SENT:
            match account.transfer_guard:
                case DuplicateGuard.VENDOR_CONSTRAINT:
                    pass
                case DuplicateGuard.NONE:
                    return find
                case DuplicateGuard.COMPENSABLE:
                    raise AssertionError("a transfer is never compensable")
        case VendorRequestState.SUCCEEDED | VendorRequestState.REFUSED:
            # An answer moves the transfer on in the same transaction.
            raise AssertionError(f"transfer {instruction.id} answered, not moved on")
    request = await _request(conn, payout, instruction, sending.secret_keys)
    await _mark_sent(conn, instruction.id)
    return CreateCall(account, instruction.request_state, request)


async def send_create(
    http: httpx2.AsyncClient, environment: Environment, call: CreateCall | FindCall
) -> CreateSent | Looked:
    match call:
        case CreateCall(account=account, request=request):
            made = await registry.create_transfer(http, environment, account, request)
            return CreateSent(call, made)
        case FindCall(account=account, reference=reference):
            found = await registry.find_transfers(http, environment, account, reference)
            return Looked(found)


def _news(shown: RailTransfer, now: datetime) -> TransferNews:
    return TransferNews(
        provider_transfer_id=shown.provider_transfer_id,
        status=shown.status,
        amount=shown.amount,
        failure=shown.failure,
        moved_at=now,
    )


async def _unanswered(
    conn: Connection,
    sending: Sending,
    payout: LockedPayout,
    instruction: Instruction,
    state: TransferState,
    detail: str,
    now: datetime,
    rng: random.Random,
) -> Done:
    """The rail showed no transfer, unless its news was here first."""
    if isinstance(sending.fact, PayoutInstructionDoubtedV1) and instruction.state in (
        TransferState.PENDING,
        TransferState.PAID,
    ):
        # The rail had it before, so its silence now moves no money.
        state = instruction.state
    elif instruction.state not in (TransferState.REQUESTED, TransferState.NEEDS_PERSON):
        return Done(Stale())
    await settle_transfer(
        conn, payout, instruction, state, detail, now, SENDER, now, rng
    )
    return Done(Applied())


async def complete_create(
    conn: Connection,
    sending: Sending,
    call: CreateCall | FindCall,
    answer: CreateSent | Looked,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    payout = await lock_payout(conn, sending.fact.payout_id)
    instruction = await instruction_of(conn, payout, sending.fact.instruction_id)
    shown: RailTransfer
    match answer.result:
        case RailTransfer() as made:
            shown = made
        case FoundTransfers(transfers=(only,)):
            shown = only
        case FoundTransfers(transfers=transfers):
            # Not shown proves nothing: it may still be on its way.
            detail = "the answer was lost, and the rail does not show the transfer"
            if transfers:
                detail = f"the rail shows {len(transfers)} transfers, not one"
            return await _unanswered(
                conn,
                sending,
                payout,
                instruction,
                TransferState.NEEDS_PERSON,
                detail,
                now,
                rng,
            )
        case TransferRefused(reason=reason):
            await _set_request(conn, instruction.id, VendorRequestState.REFUSED)
            return await _unanswered(
                conn,
                sending,
                payout,
                instruction,
                TransferState.FAILED,
                reason,
                now,
                rng,
            )
        case Unavailable(detail=detail):
            if isinstance(answer, CreateSent):
                # This call never left, so the transfer stands as before it: one sent
                # earlier without an answer may have. The retry has the same key.
                await _set_request(conn, instruction.id, answer.call.before)
            return RetryLater(f"rail unavailable: {detail}")
        case OutcomeUnknown(detail=detail):
            return RetryLater(f"rail outcome unknown: {detail}")
        case UndecodableBody(detail=detail):
            return await _unanswered(
                conn,
                sending,
                payout,
                instruction,
                TransferState.NEEDS_PERSON,
                f"the rail's answer: {detail}",
                now,
                rng,
            )
    await _set_request(conn, instruction.id, VendorRequestState.SUCCEEDED)
    fresh = await apply_news(
        conn, payout, instruction, call.account, _news(shown, now), SENDER, now, rng
    )
    if fresh:
        return Done(Applied())
    if isinstance(sending.fact, PayoutInstructionDoubtedV1):
        # The person who asked is told that nothing changed.
        detail = f"looked again: the rail says it is {shown.status}"
        await settle_transfer(
            conn,
            payout,
            instruction,
            instruction.state,
            detail,
            now,
            SENDER,
            now,
            rng,
        )
        return Done(Applied())
    return Done(Stale())


# --- rail_transfer_poll --------------------------------------------------------------


@dataclass(frozen=True)
class PollCall:
    account: RailAccount
    provider_transfer_id: RailTransferId


async def prepare_poll(
    conn: Connection, due: PayoutPollDueV1, now: datetime, rng: random.Random
) -> NoCall | PollCall:
    """The schedule is of one state, and stops once the transfer left it."""
    payout = await lock_payout(conn, due.payout_id)
    instruction = await instruction_of(conn, payout, due.instruction_id)
    if instruction.state != due.state or instruction.provider_transfer_id is None:
        return NoCall(Stale())
    account = await _rail_account(conn, instruction)
    return PollCall(account, instruction.provider_transfer_id)


async def fetch_transfer(
    http: httpx2.AsyncClient, environment: Environment, call: PollCall
) -> TransferPageResult:
    return await registry.fetch_transfer(
        http, environment, call.account, call.provider_transfer_id
    )


async def complete_poll(
    conn: Connection,
    due: PayoutPollDueV1,
    call: PollCall,
    result: TransferPageResult,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    """The page stored raw and decoded on the webhook's path, then the next look."""
    payout = await lock_payout(conn, due.payout_id)
    instruction = await instruction_of(conn, payout, due.instruction_id)
    match result:
        case TransferPage(body=body):
            await store_inbox(
                conn, call.account.id, RailStatusMode.POLL, body, now, rng
            )
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(f"rail poll: {detail}")
    if instruction.state != due.state:
        return Done(Applied())
    if (
        instruction.state == TransferState.PAID
        and now >= instruction.updated_at + RETURNS_LOOKED_FOR
    ):
        return Done(Applied())  # one that comes back later shows at the bank
    at = now + poll_wait(call.account, instruction.state)
    await schedule_poll(
        conn, payout.id, instruction.id, instruction.state, at, POLLER, now, rng
    )
    return Done(Applied())
