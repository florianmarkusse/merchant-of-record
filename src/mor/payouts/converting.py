"""Making a payout's conversions at its rail (docs/design-payouts.md §7): the effect
consumer

    rail_convert ← payout_conversion_wanted, payout_conversion_doubted,
                   payout_conversion_poll_due, bank_showed_conversion

After a `sent` conversion without an answer the account's `convert_guard` decides, as
`transfer_guard` does for a transfer: `vendor_constraint` sends again with the same key,
`none` only looks it up, and one the rail does not show goes to a person. One that a
person gave up is looked for again once our bank shows it.
"""

import random
from dataclasses import dataclass
from datetime import datetime

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId, PayoutConversionId
from mor.messaging.facts import (
    BankShowedConversionV1,
    PayoutConversionDoubtedV1,
    PayoutConversionPollDueV1,
    PayoutConversionWantedV1,
)
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.payouts.conversions import (
    Conversion,
    book_conversion,
    conversion_of,
    settle_conversion,
)
from mor.payouts.records import ConversionState
from mor.payouts.store import LockedPayout, lock_payout
from mor.rails import registry
from mor.rails.accounts import read_rail_account
from mor.rails.port import (
    ConversionRefused,
    ConversionRequest,
    ConversionResult,
    ConversionStatus,
    FindConversionsResult,
    FoundConversions,
    RailAccount,
    RailConversion,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


CONVERTER = Actor(ActorKind.SYSTEM, ActorId("rail_convert"))

type ConversionFact = (
    PayoutConversionWantedV1
    | PayoutConversionDoubtedV1
    | PayoutConversionPollDueV1
    | BankShowedConversionV1
)


@dataclass(frozen=True)
class ConvertCall:
    account: RailAccount
    request: ConversionRequest


@dataclass(frozen=True)
class FindCall:
    """Look only, never convert."""

    account: RailAccount
    reference: str


@dataclass(frozen=True)
class ConvertSent:
    result: ConversionResult


@dataclass(frozen=True)
class Looked:
    result: FindConversionsResult


async def _set_request(
    conn: Connection, conversion_id: PayoutConversionId, state: VendorRequestState
) -> None:
    await conn.execute(
        "UPDATE payout_conversion SET request_state = %(state)s WHERE id = %(id)s",
        {"state": state, "id": conversion_id},
    )


async def _mark_sent(conn: Connection, conversion_id: PayoutConversionId) -> None:
    """The committed "we are about to send" mark, before any call."""
    await conn.execute(
        "UPDATE payout_conversion SET request_state = %(sent)s, sends = sends + 1"
        " WHERE id = %(id)s",
        {"sent": VendorRequestState.SENT, "id": conversion_id},
    )


async def prepare_convert(
    conn: Connection, fact: ConversionFact, now: datetime, rng: random.Random
) -> NoCall | ConvertCall | FindCall:
    payout = await lock_payout(conn, fact.payout_id)
    conversion = await conversion_of(conn, payout, fact.conversion_id)
    account = await read_rail_account(conn, conversion.rail_account_id)
    assert account is not None, conversion.id  # its foreign key
    find = FindCall(account, str(conversion.id))
    match fact:
        case PayoutConversionDoubtedV1():
            if conversion.state != ConversionState.NEEDS_PERSON:
                return NoCall(Stale())
            return find
        case BankShowedConversionV1():
            if conversion.state not in (
                ConversionState.NEEDS_PERSON,
                ConversionState.GIVEN_UP,
            ):
                return NoCall(Stale())  # known, or its own fact is asking
            return find
        case PayoutConversionPollDueV1():
            if conversion.state != ConversionState.BOOKED:
                return NoCall(Stale())
            return find
        case PayoutConversionWantedV1():
            if conversion.state != ConversionState.REQUESTED:
                return NoCall(Stale())
    match conversion.request_state:
        case VendorRequestState.NOT_SENT:
            pass
        case VendorRequestState.SENT:
            match account.convert_guard:
                case DuplicateGuard.VENDOR_CONSTRAINT:
                    pass
                case DuplicateGuard.NONE:
                    return find
                case DuplicateGuard.COMPENSABLE:
                    raise AssertionError("a conversion is never compensable")
        case VendorRequestState.SUCCEEDED | VendorRequestState.REFUSED:
            # An answer moves the conversion on in the same transaction.
            raise AssertionError(f"conversion {conversion.id} answered, not moved on")
    await _mark_sent(conn, conversion.id)
    return ConvertCall(
        account,
        ConversionRequest(
            reference=str(conversion.id),
            sell=conversion.sell_currency,
            buy=conversion.buy_currency,
            asked=Money(conversion.asked_minor, conversion.asked_currency),
            idempotency_key=conversion.idempotency_key,
        ),
    )


async def send_convert(
    http: httpx2.AsyncClient, environment: Environment, call: ConvertCall | FindCall
) -> ConvertSent | Looked:
    match call:
        case ConvertCall(account=account, request=request):
            made = await registry.convert(http, environment, account, request)
            return ConvertSent(made)
        case FindCall(account=account, reference=reference):
            found = await registry.find_conversions(
                http, environment, account, reference
            )
            return Looked(found)


def _as_asked(conversion: Conversion, made: RailConversion) -> bool:
    if (made.sold.currency, made.bought.currency) != (
        conversion.sell_currency,
        conversion.buy_currency,
    ):
        return False
    asked = Money(conversion.asked_minor, conversion.asked_currency)
    return asked in (made.sold, made.bought)


async def _schedule_poll(
    conn: Connection,
    payout: LockedPayout,
    conversion: Conversion,
    account: RailAccount,
    now: datetime,
    rng: random.Random,
) -> None:
    due = PayoutConversionPollDueV1(payout_id=payout.id, conversion_id=conversion.id)
    at = now + account.poll_interval
    await append_fact(conn, due, CONVERTER, now, rng, deliver_at=at)


async def _shown(
    conn: Connection,
    payout: LockedPayout,
    conversion: Conversion,
    account: RailAccount,
    made: RailConversion,
    now: datetime,
    rng: random.Random,
) -> None:
    """The rail has it, also where a person gave it up. While what it bought is not
    there yet, we look again."""
    match conversion.state:
        case (
            ConversionState.REQUESTED
            | ConversionState.NEEDS_PERSON
            | ConversionState.GIVEN_UP
        ):
            await _set_request(conn, conversion.id, VendorRequestState.SUCCEEDED)
            if not _as_asked(conversion, made):
                detail = f"the rail sold {made.sold} for {made.bought}, not as asked"
                state = ConversionState.NEEDS_PERSON
                if conversion.state == ConversionState.GIVEN_UP:
                    # The payout went on without it, so it holds up nothing: the bank's
                    # entries stay in transit, where staff see them.
                    state = ConversionState.GIVEN_UP
                await settle_conversion(
                    conn,
                    payout,
                    conversion,
                    state,
                    detail,
                    CONVERTER,
                    now,
                    rng,
                )
                return
            await book_conversion(conn, payout, conversion, made, CONVERTER, now, rng)
        case ConversionState.BOOKED:
            if made.status == ConversionStatus.SETTLED:
                await settle_conversion(
                    conn,
                    payout,
                    conversion,
                    ConversionState.SETTLED,
                    None,
                    CONVERTER,
                    now,
                    rng,
                )
        case ConversionState.SETTLED | ConversionState.REFUSED:
            return
    if made.status == ConversionStatus.PENDING:
        await _schedule_poll(conn, payout, conversion, account, now, rng)


async def complete_convert(
    conn: Connection,
    fact: ConversionFact,
    call: ConvertCall | FindCall,
    answer: ConvertSent | Looked,
    now: datetime,
    rng: random.Random,
) -> Done | RetryLater:
    payout = await lock_payout(conn, fact.payout_id)
    conversion = await conversion_of(conn, payout, fact.conversion_id)
    match answer.result:
        case RailConversion() as made:
            await _shown(conn, payout, conversion, call.account, made, now, rng)
            return Done(Applied())
        case FoundConversions(conversions=(only,)):
            await _shown(conn, payout, conversion, call.account, only, now, rng)
            return Done(Applied())
        case ConversionRefused(reason=reason):
            await _set_request(conn, conversion.id, VendorRequestState.REFUSED)
            state = ConversionState.REFUSED
            detail = reason
        case FoundConversions(conversions=found):
            # Not shown proves nothing: it may still be on its way.
            state = ConversionState.NEEDS_PERSON
            detail = "the answer was lost, and the rail does not show the conversion"
            if found:
                detail = f"the rail shows {len(found)} conversions, not one"
        case UndecodableBody(detail=body):
            state = ConversionState.NEEDS_PERSON
            detail = f"the rail's answer: {body}"
        case Unavailable(detail=why):
            if isinstance(answer, ConvertSent):
                # It never left: the retry sends it with the same key.
                await _set_request(conn, conversion.id, VendorRequestState.NOT_SENT)
            return RetryLater(f"rail unavailable: {why}")
        case OutcomeUnknown(detail=why):
            return RetryLater(f"rail outcome unknown: {why}")
    match conversion.state:
        case ConversionState.REQUESTED | ConversionState.NEEDS_PERSON:
            await settle_conversion(
                conn, payout, conversion, state, detail, CONVERTER, now, rng
            )
            return Done(Applied())
        case ConversionState.BOOKED:
            return RetryLater(f"a conversion the rail made: {detail}")
        case (
            ConversionState.SETTLED | ConversionState.REFUSED | ConversionState.GIVEN_UP
        ):
            return Done(Stale())
