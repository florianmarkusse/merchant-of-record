"""What the serial payout fuzzer and the concurrent payout runs do alike: the start from
merchants with orders that are safe to pay, what the rail and our bank do, the people at
the staff pages, and the drain (docs/design-payouts.md §11)."""

import uuid
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Literal

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import (
    all_values,
    fetch_all,
)

import mor.bank.entries
from mor.audit import Actor, ActorKind
from mor.bank.port import BankAccount
from mor.bank.review import linkable
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    BankAccountId,
    BankEntryId,
    CountryCode,
    MerchantId,
    MerchantPayoutId,
    OrderId,
    PayoutConversionId,
    PayoutInstructionId,
    RailConversionId,
    RailIdempotencyKey,
    RailTransferId,
    ReturnRequestId,
)
from mor.markets.records import MarketSet
from mor.markets.store import load_market
from mor.merchants.records import KybState
from mor.merchants.return_settings import KeepIt, ReturnChoices, set_return_settings
from mor.merchants.ship_from import set_ship_from
from mor.merchants.store import create_merchant, set_kyb_state
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import find_candidates
from mor.money.amount import Money, format_major
from mor.money.currency import Currency
from mor.orders.store import lock_order
from mor.payouts.records import PayoutCurrency, PayoutMethod, PayoutRail, PayoutState
from mor.payouts.settings import (
    NewDestination,
    lock_payee,
    set_destination,
    set_payout_currency,
    set_payout_terms,
)
from mor.payouts.store import RETURNS_LOOKED_FOR
from mor.public_ids import merchant_public_id
from mor.rails.port import RailAccount, RailStatusMode
from mor.refunds.records import RefundReason
from mor.returns.records import ReturnUnits
from mor.returns.requests import (
    AskedBefore,
    ClaimDecided,
    NotReturnable,
    ReturnAsked,
    approve_claim,
    ask_return,
)
from tests.bank.support import open_bank, show_rail
from tests.flow.dispute_actions import drain_disputes
from tests.flow.payment_checks import catch_up
from tests.flow.refund_actions import Refunding, cut, run_only
from tests.flow.return_actions import send_order
from tests.helpers import ENV, KEYS, TEST_URL, crash_around_a_call
from tests.payments.support import ACTOR, Setup, Shop, quoted_session
from tests.payouts.support import (
    SAME_SITE,
    make_rail,
    next_first,
    payout_page,
    top_up,
)
from tests.quote.fixtures import WAREHOUSE
from tests.returns.support import BUYER
from tests.shipments.support import Carrier, make_carrier


PAYOUT_LOCAL_STEPS = (
    ConsumerName.MERCHANT_PAYOUT_RUN,
    ConsumerName.RAIL_INBOX_DECODE,
    ConsumerName.RAIL_EVENT_APPLY,
    ConsumerName.BANK_ENTRY_MATCH,
)
PAYOUT_CALLS = (
    ConsumerName.PAYOUT_FUND,
    ConsumerName.RAIL_CONVERT,
    ConsumerName.RAIL_TRANSFER_CREATE,
    ConsumerName.RAIL_TRANSFER_POLL,
)
RUN_ONLY = (ConsumerName.MERCHANT_PAYOUT_RUN,)
# Once decoded, what the rail and the bank said is due at the steps that use it.
DECODING = (
    ConsumerName.RAIL_TRANSFER_POLL,
    ConsumerName.RAIL_INBOX_DECODE,
    ConsumerName.BANK_STATEMENT_FETCH,
    ConsumerName.BANK_INBOX_DECODE,
)
MOVING = (ConsumerName.RAIL_CONVERT, ConsumerName.RAIL_TRANSFER_CREATE)
GATHERING = (ConsumerName.PAYOUT_FUND, ConsumerName.RAIL_CONVERT)
STAFF = Actor(ActorKind.STAFF, ActorId("staff"))
RAIL = "http://mor/_fake/rail/test-rail"
type RailFault = Literal[
    "fail_500", "fail_500_after_work", "timeout_after_work", "account_refused"
]
RAIL_FAULTS: tuple[RailFault, ...] = (
    "fail_500",
    "fail_500",
    "fail_500_after_work",
    "timeout_after_work",
    "account_refused",
)
type RailBankFault = Literal["no_reference", "rail_id_only", "charge", "listed_twice"]
RAIL_BANK_FAULTS: tuple[RailBankFault, ...] = (
    "no_reference",
    "rail_id_only",
    "rail_id_only",
    "charge",
    "listed_twice",
)
type Outcome = Literal["paid", "failed", "returned"]
type RailPush = Literal["once", "twice", "bad_signature"]
RAIL_PUSHES: tuple[RailPush, ...] = ("once", "once", "twice", "bad_signature")
NEARLY = timedelta(minutes=10)  # more than setting a scene takes
UNTIL_SAFE = timedelta(days=60)  # past any return window of the test market
BANK_LOOKS = timedelta(hours=1, minutes=1)  # past the bank reader's interval
RAIL_POLLS = timedelta(minutes=11)
# What the rail's account holds of the first payouts' money: all, enough for one of two,
# nothing, or all of it in another currency.
type Holds = Literal["plenty", "for one", "nothing", "dollars"]
HOLDS: tuple[Holds, ...] = (
    "plenty",
    "for one",
    "for one",
    "nothing",
    "dollars",
    "dollars",
)
# How far the first payouts are as the run's own steps start.
# `lost`: the first call of each to the rail never got there, so a rail without keys
# leaves it to a person.
type Begins = Literal["nearly due", "due", "waiting", "approved", "sent", "lost"]
BEGINS: tuple[Begins, ...] = (
    "due",
    "waiting",
    "waiting",
    "approved",
    "sent",
    "sent",
    "lost",
    "lost",
    "lost",
)
PEOPLE_ROUNDS = 25


@dataclass(frozen=True, kw_only=True)
class Plan:
    """What a run draws of its start. `orders`: how many of each merchant are safe to
    pay, or were but for a claim on the first (`claimed`)."""

    paid_in: Currency
    guard: DuplicateGuard
    mode: RailStatusMode
    settles_later: bool
    holds: Holds
    most_minor: int | None  # per transfer, in SGD
    reserve_bps: int
    minimum_minor: int  # of a payout in SGD
    orders: tuple[int, ...]
    claimed: bool
    begins: Begins
    bank_faults: tuple[RailBankFault, ...]  # of the rail's first movements


@dataclass(kw_only=True)
class Paying:
    """What a run's steps share. `world` is the PSP's side of it."""

    setup: Setup
    world: Refunding
    market: MarketSet
    carrier: Carrier
    merchants: list[MerchantId]
    rail: RailAccount
    banks: list[BankAccount]
    # Our references under which the rail made something once we had stopped asking.
    late: set[str]


async def _post(state: Paying, url: str, body: dict[str, object]) -> httpx2.Response:
    return await state.setup.wired.control.post(url, json=body)


# --- the start ------------------------------------------------------------------------


async def load_rates(conn: Connection, state: Paying) -> None:
    """Today's, so that nothing waits for them."""
    now = state.setup.clock[0]
    rates = tuple(replace(fx, as_of=now.date()) for fx in state.market.fx_rates)
    fresh = replace(state.market, fx_rates=rates)
    async with transaction(conn):
        await load_market(conn, fresh, "test", ACTOR, now, state.setup.rng)


async def _another_merchant(conn: Connection, setup: Setup) -> MerchantId:
    now = setup.clock[0]
    async with transaction(conn):
        seller = await create_merchant(
            conn,
            "Second Shop Co.",
            "Second Shop",
            CountryCode("VN"),
            100,
            ACTOR,
            now,
            setup.rng,
        )
        await set_ship_from(conn, seller.id, WAREHOUSE, ACTOR, now, setup.rng)
        await set_kyb_state(conn, seller.id, KybState.APPROVED, ACTOR, now, setup.rng)
    return seller.id


async def _deliver_order(
    conn: Connection, state: Paying, merchant_id: MerchantId, price: Money
) -> OrderId:
    """Paid, sent and arrived."""
    setup = state.setup
    quoted = await quoted_session(
        TEST_URL, merchant_id, price, setup.rng, setup.clock[0]
    )
    theirs = replace(
        setup,
        shop=Shop(merchant_id, setup.shop.account),
        session_id=quoted.session_id,
        option=quoted.option,
    )
    return await send_order(
        conn, theirs, state.carrier, CarrierTrackingMode.PUSH_FAT, "delivered"
    )


async def book_banks(state: Paying) -> None:
    for bank in state.banks:
        booked = await _post(state, f"{bank.base_url}/book", {})
        assert booked.status_code == 200, booked.text


async def _catch_up(conn: Connection, state: Paying) -> None:
    setup = state.setup
    await catch_up(conn, setup.wired.http, setup.clock[0], setup.rng)


async def bank_day(conn: Connection, state: Paying) -> None:
    """Each bank books what is pending, and we read and match it."""
    await book_banks(state)
    state.setup.clock[0] += BANK_LOOKS
    await _catch_up(conn, state)


async def settle_at_the_psp(conn: Connection, state: Paying) -> None:
    """What buyers paid reaches our bank and is matched."""
    await cut(state.world)
    for _ in range(2):  # an `api` account lists its lines a while later
        state.setup.clock[0] += state.setup.shop.account.settlement_interval
        await _catch_up(conn, state)
    await bank_day(conn, state)


def account_in(currency: Currency) -> NewDestination:
    return NewDestination(
        currency=currency,
        holder="Synthetic Co",
        bank="Test Bank",
        account_number="0123-456 789",
    )


async def _set_terms(conn: Connection, state: Paying, plan: Plan) -> None:
    """Every setting a payout needs, for each merchant. Their first runs are due on the
    next 1st."""
    setup = state.setup
    now = setup.clock[0]
    most = plan.most_minor
    in_sgd = PayoutCurrency(
        PayoutMethod.LOCAL_TRANSFER,
        Money(plan.minimum_minor, Currency.SGD),
        Money(100, Currency.SGD),
    )
    in_vnd = PayoutCurrency(
        PayoutMethod.LOCAL_TRANSFER,
        Money(plan.minimum_minor * 200, Currency.VND),
        Money(10_000, Currency.VND),
    )
    async with transaction(conn):
        limit = None if most is None else Money(most, Currency.SGD)
        await set_payout_currency(
            conn, in_sgd, PayoutRail(state.rail.id, limit), ACTOR, now
        )
        limit = None if most is None else Money(most * 200, Currency.VND)
        await set_payout_currency(
            conn, in_vnd, PayoutRail(state.rail.id, limit), ACTOR, now
        )
    for merchant_id in state.merchants:
        async with transaction(conn):
            payee = await lock_payee(conn, merchant_id)
            assert payee is not None
            assert await set_payout_terms(
                conn, payee, 1, plan.reserve_bps, ACTOR, now, setup.rng
            )
            new = account_in(plan.paid_in)
            refused = await set_destination(
                conn, payee, 1, new, KEYS, ACTOR, now, setup.rng
            )
            assert refused is None, refused


async def _fill(state: Paying, plan: Plan) -> None:
    amounts: tuple[Money, ...] = ()
    match plan.holds:
        case "plenty":
            amounts = (
                Money(1_000_000, Currency.SGD),
                Money(200_000_000, Currency.VND),
            )
        case "for one":
            # An order here is worth SGD 50.00, some VND 1,000,000.
            amounts = (Money(7_000, Currency.SGD),)
            if plan.paid_in == Currency.VND:
                amounts = (Money(1_400_000, Currency.VND),)
        case "nothing":
            pass
        case "dollars":
            amounts = (Money(30_000, Currency.USD),)
    for amount in amounts:
        await top_up(state.setup, state.rail, amount)


async def make_paying(
    conn: Connection, setup: Setup, world: Refunding, market: MarketSet, plan: Plan
) -> Paying:
    """The accounts and the merchants, whose goods stay with a buyer who returns them:
    an approved return is a refund with no parcel to wait for."""
    carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
    bank = await open_bank(setup)
    rail = await make_rail(
        setup, plan.guard, plan.mode, settles_later=plan.settles_later
    )
    banks = [bank]
    for currency in (Currency.SGD, Currency.VND, Currency.USD):
        shown = await show_rail(setup, rail, currency)
        if shown.id != bank.id:
            banks.append(shown)
    merchants = [setup.shop.merchant_id]
    if len(plan.orders) == 2:
        merchants.append(await _another_merchant(conn, setup))
    async with transaction(conn):
        for merchant_id in merchants:
            await set_return_settings(
                conn,
                merchant_id,
                ReturnChoices(KeepIt(), ()),
                ACTOR,
                setup.clock[0],
                setup.rng,
            )
    return Paying(
        setup=setup,
        world=world,
        market=market,
        carrier=carrier,
        merchants=merchants,
        rail=rail,
        banks=banks,
        late=set(),
    )


async def start_paying(
    conn: Connection, state: Paying, plan: Plan
) -> set[ConsumerName]:
    """Orders arrived long ago and their money is in our bank. The clock is at the next
    1st, with each merchant's first run due, or as `plan.begins` says. Whose first calls
    were lost on the way."""
    setup = state.setup
    first: OrderId | None = None
    for merchant_id, count in zip(state.merchants, plan.orders, strict=True):
        for number in range(count):
            # What a unit costs: two currencies in one balance, where there are two.
            price = Money(2_500, Currency.SGD)
            if number == 1:
                price = Money(1_999, Currency.USD)
            order_id = await _deliver_order(conn, state, merchant_id, price)
            if first is None:
                first = order_id
    if plan.claimed:
        assert first is not None
        asked = await ask_for_a_return(conn, state, first, claims=True)
        assert isinstance(asked, ReturnAsked), asked
    await settle_at_the_psp(conn, state)
    setup.clock[0] += UNTIL_SAFE
    await _catch_up(conn, state)
    await _set_terms(conn, state, plan)
    await _fill(state, plan)
    if plan.begins == "nearly due":
        setup.clock[0] = next_first(setup.clock[0]) - NEARLY
        await load_rates(conn, state)
        return set()
    await month_turns(conn, state)
    if plan.begins == "due":
        return set()
    await _catch_up(conn, state)
    if plan.begins == "waiting":
        return set()
    for payout in await payouts_waiting(conn):
        note = await press_approve(state, payout)
        assert note.startswith("approved"), note
    for fault in plan.bank_faults:
        await script_bank_fault(state, fault)
    match plan.begins:
        case "approved":
            pass
        case "sent":
            await _catch_up(conn, state)
        case "lost":
            return await lose_the_first_calls(conn, state)
    return set()


async def lose_the_first_calls(conn: Connection, state: Paying) -> set[ConsumerName]:
    """The payouts' money is gathered, and every call that moves some dies with its
    worker before it left. The next try sends it again, or only looks for it. Whose
    calls those were."""
    setup = state.setup
    died: set[ConsumerName] = set()
    await run_only(conn, state.world, (ConsumerName.PAYOUT_FUND,))
    for candidate in await find_candidates(conn, setup.clock[0], 100):
        if candidate.consumer in MOVING and await crash_around_a_call(
            candidate,
            False,
            setup.wired.http,
            setup.wired.network,
            setup.clock[0],
            setup.rng,
        ):
            died.add(candidate.consumer)
    setup.clock[0] += RAIL_POLLS
    await run_only(conn, state.world, MOVING)
    return died


async def month_turns(conn: Connection, state: Paying) -> None:
    """The clock at the next 1st, with that day's rates."""
    state.setup.clock[0] = next_first(state.setup.clock[0])
    await load_rates(conn, state)


# --- what a payout is made of ---------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class WaitingPayout:
    """One that a person has still to decide on, and the number of the account the
    merchant is now paid at."""

    id: MerchantPayoutId
    merchant_id: MerchantId
    currency: Currency
    destination: int
    paid_in: Currency  # there


async def payouts_waiting(
    conn: Connection, state: PayoutState = PayoutState.AWAITING_APPROVAL
) -> list[WaitingPayout]:
    return await fetch_all(
        conn,
        """
        SELECT p.id, r.merchant_id, p.currency, d.number AS destination,
               d.currency AS paid_in
        FROM merchant_payout p
        JOIN merchant_payout_run r ON r.id = p.run_id
        JOIN merchant_payout_destination d ON d.merchant_id = r.merchant_id
        WHERE p.state = %(state)s
          AND NOT EXISTS (SELECT 1 FROM merchant_payout_destination later
                          WHERE later.merchant_id = d.merchant_id
                            AND later.number > d.number)
        ORDER BY p.created_at, p.id, d.id
        """,
        {"state": state},
        WaitingPayout,
    )


@dataclass(frozen=True, kw_only=True)
class OurTransfer:
    """One we wrote, and how often the rail made it."""

    id: PayoutInstructionId
    payout_id: MerchantPayoutId
    key: RailIdempotencyKey
    amount_minor: int
    currency: Currency
    made: int


async def transfers_sent(conn: Connection) -> list[OurTransfer]:
    """Those that a person may look again for though nobody has to."""
    return [
        *await our_transfers(conn, "pending"),
        *await our_transfers(conn, "paid"),
    ]


async def our_transfers(conn: Connection, state: str) -> list[OurTransfer]:
    return await fetch_all(
        conn,
        """
        SELECT i.id, i.payout_id, i.idempotency_key AS key, i.amount_minor, i.currency,
               (SELECT count(*) FROM fake_vendor.rail_fake_transfer f
                WHERE f.reference = i.id::text) AS made
        FROM payout_instruction i WHERE i.state::text = %(state)s ORDER BY i.id
        """,
        {"state": state},
        OurTransfer,
    )


@dataclass(frozen=True, kw_only=True)
class OurConversion:
    id: PayoutConversionId
    payout_id: MerchantPayoutId
    key: RailIdempotencyKey
    sell_currency: Currency
    buy_currency: Currency
    asked_minor: int
    asked_currency: Currency
    made: int


async def our_conversions(conn: Connection, state: str) -> list[OurConversion]:
    return await fetch_all(
        conn,
        """
        SELECT c.id, c.payout_id, c.idempotency_key AS key, c.sell_currency,
               c.buy_currency, c.asked_minor, c.asked_currency,
               (SELECT count(*) FROM fake_vendor.rail_fake_conversion f
                WHERE f.reference = c.id::text) AS made
        FROM payout_conversion c WHERE c.state::text = %(state)s ORDER BY c.id
        """,
        {"state": state},
        OurConversion,
    )


# --- the rail -------------------------------------------------------------------------


@dataclass(frozen=True)
class TheirTransfer:
    id: RailTransferId
    status: str


async def transfers_there(conn: Connection) -> list[TheirTransfer]:
    """Those that can still go on."""
    return await fetch_all(
        conn,
        "SELECT id, status::text AS status FROM fake_vendor.rail_fake_transfer"
        " WHERE status IN ('pending', 'paid') ORDER BY id",
        {},
        TheirTransfer,
    )


def next_outcomes(transfer: TheirTransfer) -> tuple[Outcome, ...]:
    if transfer.status == "pending":
        return ("paid", "paid", "failed")
    return ("returned",)


async def end_transfer(
    state: Paying, transfer_id: RailTransferId, outcome: Outcome, push: RailPush
) -> bool:
    """False if another task ended it meanwhile."""
    told = await _post(
        state,
        f"{RAIL}/transfers/{transfer_id}/release",
        {"outcome": outcome, "push": push},
    )
    assert told.status_code in (200, 409), told.text
    return told.status_code == 200


async def settle_conversions(state: Paying) -> None:
    told = await _post(state, f"{RAIL}/conversions/settle", {})
    assert told.status_code == 204, told.text


async def send_rail_events_again(state: Paying) -> None:
    told = await _post(state, f"{RAIL}/events/redeliver", {})
    assert told.status_code == 200, told.text


async def script_rail_fault(state: Paying, fault: RailFault) -> None:
    told = await _post(
        state, "http://mor/_fake/rail/fault", {"account": "test-rail", "fault": fault}
    )
    assert told.status_code == 204, told.text


async def script_bank_fault(state: Paying, fault: RailBankFault) -> None:
    told = await _post(state, f"{RAIL}/bank-fault", {"fault": fault})
    assert told.status_code == 204, told.text


async def _arrives_late(
    state: Paying, url: str, reference: str, key: str, body: dict[str, object]
) -> None:
    """Marked first: what it does may be seen before its answer is."""
    state.late.add(reference)
    try:
        await state.setup.wired.control.post(
            url, json={"reference": reference} | body, headers={"idempotency-key": key}
        )
    except httpx2.ReadTimeout:
        pass  # a scripted hang; nobody reads the answer


async def a_transfer_arrives_late(state: Paying, transfer: OurTransfer) -> None:
    """The rail makes one that a person gave up, as its first call was on its way."""
    amount = Money(transfer.amount_minor, transfer.currency)
    await _arrives_late(
        state,
        f"{RAIL}/transfers",
        str(transfer.id),
        transfer.key,
        {
            "amount": format_major(amount),
            "currency": transfer.currency.value,
            "method": PayoutMethod.LOCAL_TRANSFER.value,
            "holder": "Synthetic Co",
            "bank": "Test Bank",
            "account_number": "0123456789",
        },
    )


async def a_conversion_arrives_late(state: Paying, conversion: OurConversion) -> None:
    asked = format_major(Money(conversion.asked_minor, conversion.asked_currency))
    sells = conversion.asked_currency == conversion.sell_currency
    await _arrives_late(
        state,
        f"{RAIL}/conversions",
        str(conversion.id),
        conversion.key,
        {
            "sell_currency": conversion.sell_currency.value,
            "buy_currency": conversion.buy_currency.value,
            "sell_amount" if sells else "buy_amount": asked,
        },
    )


# --- the people -----------------------------------------------------------------------


async def _staff_form(state: Paying, url: str, form: dict[str, str]) -> str:
    """What the page then says."""
    sent = await state.setup.wired.control.post(url, data=form, headers=SAME_SITE)
    assert sent.status_code == 303, (url, sent.text)
    return httpx2.URL(sent.headers["location"]).params["note"]


async def press_approve(
    state: Paying, payout: WaitingPayout, *, stale: bool = False
) -> str:
    """`stale`: from a page that showed another account."""
    seen = payout.destination - 1 if stale else payout.destination
    return await _staff_form(
        state, f"{payout_page(payout.id)}/approve", {"destination": str(seen)}
    )


async def press_refuse(state: Paying, payout_id: MerchantPayoutId) -> str:
    return await _staff_form(state, f"{payout_page(payout_id)}/refuse", {})


async def press_look_for_money(state: Paying, payout_id: MerchantPayoutId) -> str:
    return await _staff_form(state, f"{payout_page(payout_id)}/look-for-money", {})


type OfStuck = Literal["look-again", "give-up"]


async def press_transfer(state: Paying, stuck: OurTransfer, step: OfStuck) -> str:
    return await _staff_form(
        state,
        f"{payout_page(stuck.payout_id)}/{step}",
        {"transfer": str(stuck.id)},
    )


async def press_conversion(state: Paying, stuck: OurConversion, step: OfStuck) -> str:
    step_of = "look-for-conversion" if step == "look-again" else "give-up-conversion"
    return await _staff_form(
        state,
        f"{payout_page(stuck.payout_id)}/{step_of}",
        {"conversion": str(stuck.id)},
    )


@dataclass(frozen=True)
class NextNumbers:
    terms: int
    destination: int


async def next_numbers(conn: Connection, merchant_id: MerchantId) -> NextNumbers:
    """As the merchant's page shows them."""
    found = await fetch_all(
        conn,
        """
        SELECT (SELECT count(*) + 1 FROM merchant_payout_terms
                WHERE merchant_id = %(merchant)s) AS terms,
               (SELECT count(*) + 1 FROM merchant_payout_destination
                WHERE merchant_id = %(merchant)s) AS destination
        """,
        {"merchant": merchant_id},
        NextNumbers,
    )
    return found[0]


async def press_terms(
    state: Paying, merchant_id: MerchantId, number: int, percent: int
) -> str:
    return await _staff_form(
        state,
        f"http://mor/staff/payouts/{merchant_public_id(merchant_id)}/terms",
        {"number": str(number), "reserve": str(percent)},
    )


async def press_destination(
    state: Paying, merchant_id: MerchantId, number: int, currency: Currency
) -> str:
    new = account_in(currency)
    return await _staff_form(
        state,
        f"http://mor/staff/payouts/{merchant_public_id(merchant_id)}/destination",
        {
            "number": str(number),
            "currency": currency.value,
            "holder": new.holder,
            "bank": new.bank,
            "account_number": new.account_number,
        },
    )


@dataclass(frozen=True, kw_only=True)
class Link:
    """What a person may say an entry of a rail is, and what the entry says."""

    bank_id: BankAccountId
    entry_id: BankEntryId
    what: str  # as the form names it
    amount_minor: int
    remittance: str


@dataclass(frozen=True)
class _OpenEntry:
    id: BankEntryId
    amount_minor: int
    remittance: str


async def links_offered(conn: Connection, state: Paying) -> list[Link]:
    """Of what the rail moved. A PSP's credits are for the settlement fuzzers."""
    offered: list[Link] = []
    for bank in state.banks:
        choices = await linkable(conn, bank.id)
        entries = await fetch_all(
            conn,
            """
            SELECT e.id, e.amount_minor, e.remittance FROM bank_entry e
            WHERE e.bank_account_id = %(bank)s AND e.counterparty = 'Fake Rail Ltd'
              AND NOT EXISTS (SELECT 1 FROM bank_match m WHERE m.entry_id = e.id)
            ORDER BY e.id
            """,
            {"bank": bank.id},
            _OpenEntry,
        )
        for entry in entries:
            side = mor.bank.entries.side_of(entry.amount_minor)
            for choice in choices:
                if choice.side != side:
                    continue
                match choice.named:
                    case mor.bank.entries.PspPayout():
                        continue
                    case mor.bank.entries.Transfer(instruction_id=named):
                        what = f"transfer:{named}"
                    case mor.bank.entries.Conversion(conversion_id=named):
                        what = f"conversion:{named}"
                    case mor.bank.entries.Carrier(carrier=named):
                        what = f"carrier:{named}"
                offered.append(
                    Link(
                        bank_id=bank.id,
                        entry_id=entry.id,
                        what=what,
                        amount_minor=entry.amount_minor,
                        remittance=entry.remittance,
                    )
                )
    return offered


async def press_link(state: Paying, link: Link) -> str:
    return await _staff_form(
        state,
        f"http://mor/staff/bank/{link.bank_id}/entries/{link.entry_id}/link",
        {"what": link.what},
    )


# --- the buyers -----------------------------------------------------------------------


async def ask_for_a_return(
    conn: Connection, state: Paying, order_id: OrderId, *, claims: bool
) -> ReturnAsked | AskedBefore | NotReturnable:
    """One unit. A claim waits for a person; a withdrawal is approved at once."""
    setup = state.setup
    async with transaction(conn):
        order = await lock_order(conn, order_id)
        return await ask_return(
            conn,
            order,
            1,
            RefundReason.DEFECTIVE if claims else RefundReason.WITHDRAWAL,
            "a seam is open" if claims else "",
            [ReturnUnits(0, 1)],
            ENV,
            BUYER,
            setup.clock[0],
            setup.rng,
        )


async def claims_open(conn: Connection) -> list[ReturnRequestId]:
    found = await all_values(
        conn,
        "SELECT id FROM return_request WHERE state = 'requested' ORDER BY id",
        {},
        uuid.UUID,
    )
    return [ReturnRequestId(claim) for claim in found]


async def approve_open_claim(
    conn: Connection, state: Paying, return_id: ReturnRequestId
) -> bool:
    """False if its units were refunded since, or a person decided before."""
    async with transaction(conn):
        done = await approve_claim(
            conn, return_id, STAFF, state.setup.clock[0], state.setup.rng
        )
    return done == ClaimDecided()


# --- the drain ------------------------------------------------------------------------


async def _faults_off(conn: Connection, state: Paying) -> None:
    async with transaction(conn):
        for table in ("rail_fake_scripted", "rail_fake_bank_fault"):
            await _clear(conn, table)
    state.setup.wired.network.refuse_next = 0
    state.setup.wired.network.crash_next = None


async def _clear(
    conn: Connection, table: Literal["rail_fake_scripted", "rail_fake_bank_fault"]
) -> None:
    match table:
        case "rail_fake_scripted":
            await conn.execute(
                """
                WITH faults AS (
                  SELECT account FROM fake_vendor.rail_fake_scripted
                  ORDER BY account FOR UPDATE
                )
                DELETE FROM fake_vendor.rail_fake_scripted f USING faults
                WHERE f.account = faults.account
                """
            )
        case "rail_fake_bank_fault":
            await conn.execute(
                """
                WITH faults AS (
                  SELECT account FROM fake_vendor.rail_fake_bank_fault
                  ORDER BY account FOR UPDATE
                )
                DELETE FROM fake_vendor.rail_fake_bank_fault f USING faults
                WHERE f.account = faults.account
                """
            )


async def _people_and_the_rail(conn: Connection, state: Paying) -> bool:
    """Whether anything still waited: a payout for its approval or its money, a transfer
    or a conversion for its end or for a person."""
    waited = False
    for payout in await payouts_waiting(conn):
        waited = True
        await press_approve(state, payout)
    for payout in await payouts_waiting(conn, PayoutState.FUNDING):
        waited = True
        await press_look_for_money(state, payout.id)
    await settle_conversions(state)
    for conversion in await our_conversions(conn, "needs_person"):
        waited = True
        step: OfStuck = "look-again" if conversion.made > 0 else "give-up"
        await press_conversion(state, conversion, step)
    for transfer in await our_transfers(conn, "needs_person"):
        waited = True
        step = "look-again" if transfer.made > 0 else "give-up"
        await press_transfer(state, transfer, step)
    for theirs in await transfers_there(conn):
        if theirs.status == "pending":
            waited = True
            assert await end_transfer(state, theirs.id, "paid", "once")
    return waited


async def _until_nothing_waits(conn: Connection, state: Paying) -> None:
    for _ in range(PEOPLE_ROUNDS):
        waited = await _people_and_the_rail(conn, state)
        await _catch_up(conn, state)
        state.setup.clock[0] += RAIL_POLLS
        await _catch_up(conn, state)
        if not waited:
            return
    raise AssertionError("payouts still waited after every round of people")


@dataclass(frozen=True, kw_only=True)
class _MadeAfterAll:
    """At the rail, of what a person gave up and we still believe was never made."""

    what: str
    payout_id: MerchantPayoutId
    rail_id: RailTransferId | RailConversionId
    leaves_minor: int
    said_to_be_another: bool  # a person linked an entry to it, so no other is offered


async def _people_find_what_was_made_after_all(conn: Connection, state: Paying) -> None:
    """A rail that is polled does not tell, and the bank may name only the rail's id,
    which we never learned, or nothing. A person who looks at the rail knows it: they
    link the entry, which has us ask the rail, or where an entry was linked before,
    wrongly, have us look again."""
    found = await fetch_all(
        conn,
        """
        SELECT 'transfer:' || f.reference AS what, i.payout_id, f.id AS rail_id,
               i.amount_minor AS leaves_minor,
               EXISTS (SELECT 1 FROM bank_match m
                       WHERE m.instruction_id = i.id AND m.side = 'out'
                         AND m.actor_kind = 'staff') AS said_to_be_another
        FROM fake_vendor.rail_fake_transfer f
        JOIN payout_instruction i ON i.id::text = f.reference
        WHERE i.state = 'given_up'
        UNION ALL
        SELECT 'conversion:' || f.reference AS what, c.payout_id, f.id AS rail_id,
               f.sold_minor AS leaves_minor,
               EXISTS (SELECT 1 FROM bank_match m
                       WHERE m.conversion_id = c.id
                         AND m.actor_kind = 'staff') AS said_to_be_another
        FROM fake_vendor.rail_fake_conversion f
        JOIN payout_conversion c ON c.id::text = f.reference
        WHERE c.state = 'given_up'
        ORDER BY what, payout_id, rail_id, leaves_minor, said_to_be_another
        """,
        {},
        _MadeAfterAll,
    )
    for made in found:
        if made.said_to_be_another:
            kind, _, named_id = made.what.partition(":")
            step = "look-again" if kind == "transfer" else "look-for-conversion"
            note = await _staff_form(
                state, f"{payout_page(made.payout_id)}/{step}", {kind: named_id}
            )
            assert "needs nobody" not in note, note
            continue
        for link in await links_offered(conn, state):
            named = made.rail_id in mor.bank.entries.tokens(link.remittance)
            if link.what == made.what and (
                named or link.amount_minor == -made.leaves_minor
            ):
                assert await press_link(state, link) == "linked", link
                break


async def _people_look_again_for_what_came_back(
    conn: Connection, state: Paying
) -> None:
    """A polled rail does not tell of money that came back after it was last asked, and
    the bank may show it and name nothing. A person who looks at the rail knows it. Only
    those: any other the rail or the bank has to tell us of."""
    unseen = await fetch_all(
        conn,
        """
        SELECT i.id, i.payout_id, i.idempotency_key AS key, i.amount_minor, i.currency,
               1::bigint AS made
        FROM payout_instruction i
        JOIN rail_account a ON a.id = i.rail_account_id
        WHERE i.state = 'paid' AND a.status_mode = 'poll'
          AND EXISTS (
            SELECT 1 FROM fake_vendor.rail_fake_transfer f
            JOIN fake_vendor.rail_fake_event e ON e.transfer_id = f.id
            WHERE f.reference = i.id::text AND e.kind = 'returned'
              AND e.occurred_at >= i.updated_at + %(looked_for)s)
          AND NOT EXISTS (SELECT 1 FROM bank_match m
                          WHERE m.instruction_id = i.id AND m.side = 'in')
        ORDER BY i.id, a.id
        """,
        {"looked_for": RETURNS_LOOKED_FOR},
        OurTransfer,
    )
    for transfer in unseen:
        note = await press_transfer(state, transfer, "look-again")
        assert "nothing done" not in note, note


async def drain_payouts(conn: Connection, state: Paying) -> None:
    """With faults off and money at the rail: people decide all that waits, every
    transfer ends, a last month is paid, and our bank shows all of it."""
    await _faults_off(conn, state)
    for claim in await claims_open(conn):
        await approve_open_claim(conn, state, claim)
    await drain_disputes(conn, state.world)
    await top_up(state.setup, state.rail, Money(100_000_000, Currency.SGD))
    await top_up(state.setup, state.rail, Money(2_000_000_000, Currency.VND))
    await load_rates(conn, state)
    await _until_nothing_waits(conn, state)
    await bank_day(conn, state)
    await month_turns(conn, state)
    await _until_nothing_waits(conn, state)
    await send_rail_events_again(state)
    # The second day: what the rail said of a movement the first one showed.
    for _ in range(2):
        await bank_day(conn, state)
        await _people_find_what_was_made_after_all(conn, state)
        await _people_look_again_for_what_came_back(conn, state)
        await _until_nothing_waits(conn, state)


async def orders_of(conn: Connection, payout_id: MerchantPayoutId) -> list[OrderId]:
    found = await all_values(
        conn,
        "SELECT order_id AS id FROM merchant_payout_order"
        " WHERE payout_id = %(payout)s ORDER BY order_id",
        {"payout": payout_id},
        uuid.UUID,
    )
    return [OrderId(order) for order in found]


async def run_months_payouts(conn: Connection, state: Paying) -> None:
    """The runs that are due, and nothing else."""
    await run_only(conn, state.world, RUN_ONLY)
