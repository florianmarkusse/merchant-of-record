"""Gathering an approved payout's money in its rail's account (docs/design-payouts.md
§7): the effect consumer

    payout_fund ← merchant_payout_approved, payout_funding_due,
                  payout_conversion_ended

It asks the rail what the account holds, and `mor.payouts.buying` what to do about it:
write the transfers, write one conversion for `mor.payouts.converting`, or wait.

A balance is asked for outside any transaction, so another payout may use the account
meanwhile. Every transfer and conversion written raises the account's `uses`; if that
moved, the balance says nothing any more and is asked for again. No clock decides.
"""

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx2
from messaging_kit.outcome import Again, Applied, Done, NoCall, RetryLater, Stale

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId
from mor.ledger.store import record_entry
from mor.messaging.facts import (
    MerchantPayoutApprovedV1,
    PayoutConversionEndedV1,
    PayoutFundingDueV1,
)
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.buying import Buys, Enough, Waits, fund
from mor.payouts.conversions import (
    PayoutFunding,
    conversion_fees_left,
    conversions_of,
    funding_of,
    insert_conversion,
    is_open,
    promised,
    refused_in,
    set_wait,
    unsure_currencies,
)
from mor.payouts.entries import fee_cleared_entry
from mor.payouts.rates import reference_rates
from mor.payouts.records import FundingWait, PayoutState
from mor.payouts.settings import lock_payee
from mor.payouts.store import (
    LockedPayout,
    insert_instruction,
    lock_payout,
    payout_merchant,
    set_payout_state,
)
from mor.payouts.transfers import split
from mor.rails import registry
from mor.rails.accounts import (
    count_use,
    lock_rail_account,
    rail_account_uses,
    read_rail_account,
)
from mor.rails.port import RailAccount, RailBalances, RailBalancesResult
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


FUNDER = Actor(ActorKind.SYSTEM, ActorId("payout_fund"))
LOOK_AGAIN = timedelta(days=1)  # for a rate, or for more money

type FundingFact = (
    MerchantPayoutApprovedV1 | PayoutFundingDueV1 | PayoutConversionEndedV1
)


@dataclass(frozen=True, kw_only=True)
class BalancesCall:
    """`uses` was read first: what the rest leaves out raised it."""

    account: RailAccount
    uses: int
    promised: tuple[Money, ...]
    unsure: frozenset[Currency]


async def prepare_fund(
    conn: Connection, fact: FundingFact, now: datetime, rng: random.Random
) -> NoCall | BalancesCall:
    payout = await lock_payout(conn, fact.payout_id)
    if payout.state != PayoutState.FUNDING:
        return NoCall(Stale())
    funding = await funding_of(conn, payout)
    match fact:
        case PayoutFundingDueV1(round=waited_in):
            if waited_in != funding.round:
                return NoCall(Stale())  # it looked since
        case MerchantPayoutApprovedV1() | PayoutConversionEndedV1():
            pass
    for conversion in await conversions_of(conn, payout):
        if is_open(conversion.state):
            return NoCall(Stale())  # its end looks again
    account_id = funding.rail_account_id
    account = await read_rail_account(conn, account_id)
    assert account is not None, payout.id  # its foreign key
    uses = await rail_account_uses(conn, account_id)
    return BalancesCall(
        account=account,
        uses=uses,
        promised=tuple(await promised(conn, account_id, payout)),
        unsure=await unsure_currencies(conn, account_id, payout),
    )


async def ask_balances(
    http: httpx2.AsyncClient, environment: Environment, call: BalancesCall
) -> RailBalancesResult:
    return await registry.fetch_balances(http, environment, call.account)


def _free(balances: RailBalances, taken: tuple[Money, ...]) -> dict[Currency, int]:
    """Below zero where a transfer had left already and is taken off twice: too much is
    bought then, never too little."""
    free: dict[Currency, int] = {}
    for amount in balances.amounts:
        free[amount.currency] = free.get(amount.currency, 0) + amount.amount_minor
    for amount in taken:
        free[amount.currency] = free.get(amount.currency, 0) - amount.amount_minor
    return free


async def _write_transfers(
    conn: Connection,
    payout: LockedPayout,
    funding: PayoutFunding,
    now: datetime,
    rng: random.Random,
) -> None:
    """The payout goes out, and the conversion fees of its merchant's paid orders are
    held against what converting cost."""
    payout = await set_payout_state(conn, payout, PayoutState.INSTRUCTED, now)
    amounts = split(payout.amount.amount_minor, funding.most_per_transfer_minor)
    for number, amount_minor in enumerate(amounts, start=1):
        await insert_instruction(
            conn,
            payout,
            number,
            funding.rail_account_id,
            Money(amount_minor, payout.amount.currency),
            FUNDER,
            now,
            rng,
        )
    fees = await conversion_fees_left(conn, payout.merchant_id)
    if fees:
        await record_entry(
            conn, fee_cleared_entry(payout.run_id, fees, FUNDER, now, rng)
        )


async def complete_fund(
    conn: Connection,
    fact: FundingFact,
    call: BalancesCall,
    balances: RailBalancesResult,
    now: datetime,
    rng: random.Random,
) -> Done | Again | RetryLater:
    """Locks the merchant, whose fees it clears, then the payout, then the account."""
    match balances:
        case RailBalances():
            pass
        case (
            Unavailable(detail=detail)
            | OutcomeUnknown(detail=detail)
            | UndecodableBody(detail=detail)
        ):
            return RetryLater(f"rail balances: {detail}")
    merchant_id = await payout_merchant(conn, fact.payout_id)
    assert merchant_id is not None, "nothing deletes a payout"
    await lock_payee(conn, merchant_id)
    payout = await lock_payout(conn, fact.payout_id)
    if payout.state != PayoutState.FUNDING:
        return Done(Stale())
    funding = await funding_of(conn, payout)
    account = await lock_rail_account(conn, call.account.id)
    if account.uses != call.uses:
        return Again()
    paid_in = payout.amount.currency
    rates = await reference_rates(conn, paid_in, now.date())
    conversions = await conversions_of(conn, payout)
    decision = fund(
        payout.amount,
        _free(balances, call.promised),
        call.unsure,
        rates.into,
        refused_in(conversions, funding.round),
    )
    match decision:
        case Enough():
            await count_use(conn, account)
            await set_wait(conn, payout, funding, None, now)
            await _write_transfers(conn, payout, funding, now, rng)
        case Buys():
            assert rates.load_id is not None, "its rate came from a load"
            await count_use(conn, account)
            await set_wait(conn, payout, funding, None, now)
            await insert_conversion(
                conn,
                payout,
                funding,
                len(conversions) + 1,
                decision,
                rates.load_id,
                FUNDER,
                now,
                rng,
            )
        case Waits(wait=wait):
            waits_in = await set_wait(conn, payout, funding, wait, now)
            match wait:
                case FundingWait.TURN:
                    at = now + call.account.poll_interval
                case FundingWait.RATE | FundingWait.MONEY:
                    at = now + LOOK_AGAIN
            due = PayoutFundingDueV1(payout_id=payout.id, round=waits_in)
            await append_fact(conn, due, FUNDER, now, rng, deliver_at=at)
    return Done(Applied())
