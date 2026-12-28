"""Whether a payout is sent (docs/design-payouts.md §6), and what a person does with a
transfer they doubt, or a conversion whose answer was lost.

    awaiting_approval ─▶ funding      approved, for good: `mor.payouts.funding` gathers
                                      its money and writes its transfers
                      └▶ withdrawn    it no longer fits, or a person refused it

A person and a rule approve through the same `approve`. Under the merchant's lock the
balance is read again: a refund since the run may have taken what the payout sends.
Never commits.
"""

import random
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from postgresql_kit.rows import fetch_all, one_row

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    MerchantPayoutDestinationId,
    MerchantPayoutId,
    PayoutConversionId,
    PayoutInstructionId,
)
from mor.ledger.store import record_entry
from mor.merchants.records import KybState
from mor.messaging.facts import (
    MerchantPayoutApprovedV1,
    MerchantPayoutWithdrawnV1,
    PayoutConversionDoubtedV1,
    PayoutFundingDueV1,
    PayoutInstructionDoubtedV1,
)
from mor.messaging.store import append_fact
from mor.money.currency import Currency
from mor.payouts.balance import MerchantBalance, merchant_balance
from mor.payouts.conversions import (
    conversion_of,
    funding_of,
    settle_conversion,
    start_funding,
)
from mor.payouts.entries import SentPart, withdrawn_entry
from mor.payouts.records import (
    ConversionState,
    Destination,
    PayoutDecision,
    PayoutRail,
    PayoutState,
    WithdrawnReason,
)
from mor.payouts.settings import LockedPayee, destination_in_force, payout_rail
from mor.payouts.store import (
    LockedPayout,
    instruction_of,
    lock_payout,
    set_payout_state,
    settle_transfer,
)
from mor.payouts.transfers import TransferState, can_look_again


type ApprovalNeeded = Literal["by_person", "automatic"]


def approval_needed() -> ApprovalNeeded:
    """A person approves every payout. A limit per merchant would be decided here, from
    the payout and the merchant's terms, and nothing else would change."""
    return "by_person"


# --- why one cannot be approved now --------------------------------------------------


type Blocker = Literal["merchant_not_approved", "no_rail"]


def blocker_of(kyb_state: KybState, rail: PayoutRail | None) -> Blocker | None:
    """What stands in the way until somebody changes it. The page and the handler both
    ask it."""
    if kyb_state != KybState.APPROVED:
        return "merchant_not_approved"
    if rail is None:
        return "no_rail"
    return None


def misfit_of(
    paid_in: Currency, destination: Destination, balance: MerchantBalance
) -> WithdrawnReason | None:
    """Why approving the payout withdraws it instead, for a new one to be made. The page
    says so beforehand."""
    if destination.currency != paid_in:
        return WithdrawnReason.CURRENCY_CHANGED
    # The run took every currency's payable down to nothing, so what is below it now
    # came off since.
    for each in balance.currencies:
        if each.payable_minor < 0:
            return WithdrawnReason.BALANCE_CHANGED
    return None


# --- the decision --------------------------------------------------------------------


@dataclass(frozen=True)
class Approved:
    pass


@dataclass(frozen=True)
class Withdrawn:
    reason: WithdrawnReason


@dataclass(frozen=True)
class NotWaiting:
    """It was approved or withdrawn before."""


@dataclass(frozen=True)
class DestinationChanged:
    """Since the page that asked for the approval was shown."""


@dataclass(frozen=True)
class Blocked:
    blocker: Blocker


type ApprovalResult = Approved | Withdrawn | NotWaiting | DestinationChanged | Blocked


async def _write_decision(
    conn: Connection,
    payout: LockedPayout,
    decision: PayoutDecision,
    reason: WithdrawnReason | None,
    destination_id: MerchantPayoutDestinationId | None,
    actor: Actor,
    now: datetime,
) -> None:
    await conn.execute(
        """
        INSERT INTO merchant_payout_decision
          (payout_id, decision, reason, destination_id, decided_at, actor_kind,
           actor_id)
        VALUES (%(payout)s, %(decision)s, %(reason)s, %(destination)s, %(now)s,
                %(actor_kind)s, %(actor_id)s)
        """,
        {
            "payout": payout.id,
            "decision": decision,
            "reason": reason,
            "destination": destination_id,
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )


async def approve(
    conn: Connection,
    payee: LockedPayee,
    payout_id: MerchantPayoutId,
    destination_seen: int,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> ApprovalResult:
    """`destination_seen` is the number of the account shown with the payout: it goes
    where the approver saw it go."""
    payout = await lock_payout(conn, payout_id)
    assert payout.merchant_id == payee.merchant_id, payout_id
    if payout.state != PayoutState.AWAITING_APPROVAL:
        return NotWaiting()
    destination = await destination_in_force(conn, payee.merchant_id)
    assert destination is not None, "a merchant without one has no payouts"
    if destination.number != destination_seen:
        return DestinationChanged()
    rail = await payout_rail(conn, payout.amount.currency)
    blocker = blocker_of(payee.kyb_state, rail)
    if blocker is not None:
        return Blocked(blocker)
    assert rail is not None, "it would block"
    balance = await merchant_balance(conn, payee.merchant_id, now)
    misfit = misfit_of(payout.amount.currency, destination, balance)
    if misfit is not None:
        return await _withdraw(conn, payout, misfit, actor, now, rng)
    await _write_decision(
        conn, payout, PayoutDecision.APPROVED, None, destination.id, actor, now
    )
    await set_payout_state(conn, payout, PayoutState.FUNDING, now)
    await start_funding(conn, payout, rail, now)
    approved = MerchantPayoutApprovedV1(payout_id=payout.id)
    await append_fact(conn, approved, actor, now, rng)
    return Approved()


async def refuse(
    conn: Connection,
    payee: LockedPayee,
    payout_id: MerchantPayoutId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Withdrawn | NotWaiting:
    """A person says no. The money waits in the balance for the next month."""
    payout = await lock_payout(conn, payout_id)
    assert payout.merchant_id == payee.merchant_id, payout_id
    if payout.state != PayoutState.AWAITING_APPROVAL:
        return NotWaiting()
    return await _withdraw(conn, payout, WithdrawnReason.REFUSED, actor, now, rng)


@dataclass(frozen=True)
class _RunRow:
    month: date
    number: int


async def _withdraw(
    conn: Connection,
    payout: LockedPayout,
    reason: WithdrawnReason,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Withdrawn:
    """Its orders stay released and its reserve stays held: only what it would have sent
    goes back."""
    parts = await fetch_all(
        conn,
        """
        SELECT currency, payable_minor - reserve_minor AS rest_minor, paid_minor
        FROM merchant_payout_part WHERE payout_id = %(payout)s ORDER BY currency
        """,
        {"payout": payout.id},
        SentPart,
    )
    await record_entry(
        conn,
        withdrawn_entry(
            payout.run_id,
            payout.merchant_id,
            parts,
            payout.amount,
            payout.transfer_fee,
            actor,
            now,
            rng,
        ),
    )
    await _write_decision(
        conn, payout, PayoutDecision.WITHDRAWN, reason, None, actor, now
    )
    await set_payout_state(conn, payout, PayoutState.WITHDRAWN, now)
    run = await one_row(
        conn,
        "SELECT month, number FROM merchant_payout_run WHERE id = %(run)s",
        {"run": payout.run_id},
        _RunRow,
    )
    await append_fact(
        conn,
        MerchantPayoutWithdrawnV1(
            merchant_id=payout.merchant_id,
            payout_id=payout.id,
            month=run.month,
            run_number=run.number,
            reason=reason,
        ),
        actor,
        now,
        rng,
    )
    return Withdrawn(reason)


# --- a transfer in doubt -------------------------------------------------------------


@dataclass(frozen=True)
class Done:
    pass


@dataclass(frozen=True)
class NotStuck:
    """It needs no person, or not any more."""


async def look_again(
    conn: Connection,
    payout_id: MerchantPayoutId,
    instruction_id: PayoutInstructionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Done | NotStuck:
    """Ask the rail once more what it has of the transfer. Never sends it."""
    payout = await lock_payout(conn, payout_id)
    instruction = await instruction_of(conn, payout, instruction_id)
    if not can_look_again(instruction.state):
        return NotStuck()
    doubted = PayoutInstructionDoubtedV1(
        payout_id=payout.id, instruction_id=instruction.id
    )
    await append_fact(conn, doubted, actor, now, rng)
    return Done()


async def give_up(
    conn: Connection,
    payout_id: MerchantPayoutId,
    instruction_id: PayoutInstructionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Done | NotStuck:
    """A person looked at the rail and it never sent the transfer: the money is the
    merchant's balance again. If the rail made it after all, its news takes it back."""
    payout = await lock_payout(conn, payout_id)
    instruction = await instruction_of(conn, payout, instruction_id)
    if instruction.state != TransferState.NEEDS_PERSON:
        return NotStuck()
    await settle_transfer(
        conn,
        payout,
        instruction,
        TransferState.GIVEN_UP,
        "a person found that it was never sent",
        now,
        actor,
        now,
        rng,
    )
    return Done()


# --- the money of an approved one ----------------------------------------------------


async def look_for_money(
    conn: Connection,
    payout_id: MerchantPayoutId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Done | NotStuck:
    """Look now, not at the next daily look: somebody put money in the account, or
    loaded new rates."""
    payout = await lock_payout(conn, payout_id)
    if payout.state != PayoutState.FUNDING:
        return NotStuck()
    funding = await funding_of(conn, payout)
    if funding.waits_for is None:
        return NotStuck()
    due = PayoutFundingDueV1(payout_id=payout.id, round=funding.round)
    await append_fact(conn, due, actor, now, rng)
    return Done()


async def look_for_conversion(
    conn: Connection,
    payout_id: MerchantPayoutId,
    conversion_id: PayoutConversionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Done | NotStuck:
    """Ask the rail once more whether it made it. Never converts."""
    payout = await lock_payout(conn, payout_id)
    conversion = await conversion_of(conn, payout, conversion_id)
    if conversion.state != ConversionState.NEEDS_PERSON:
        return NotStuck()
    doubted = PayoutConversionDoubtedV1(
        payout_id=payout.id, conversion_id=conversion.id
    )
    await append_fact(conn, doubted, actor, now, rng)
    return Done()


async def give_up_conversion(
    conn: Connection,
    payout_id: MerchantPayoutId,
    conversion_id: PayoutConversionId,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Done | NotStuck:
    """A person looked at the rail and it never converted: the payout looks at the
    account again, and buys what is missing."""
    payout = await lock_payout(conn, payout_id)
    conversion = await conversion_of(conn, payout, conversion_id)
    if conversion.state != ConversionState.NEEDS_PERSON:
        return NotStuck()
    await settle_conversion(
        conn,
        payout,
        conversion,
        ConversionState.GIVEN_UP,
        "a person found that it was never made",
        actor,
        now,
        rng,
    )
    return Done()
