"""Settlement (docs/design-payments.md §7) as a Hypothesis state machine
against mor_test, the fake PSP and the worker: the stage after the capture,
in a machine of its own so it neither dilutes the order fuzzer's reach nor
waits behind it (docs/design-architecture.md §10).

The run starts deep: one to three sessions of one shop, each paid by card
and approved at the PSP; for each the run draws whether our books have
caught up (the order made) or not, so settlement can get ahead of them.
The account's wiring and its settlement mode (report file or API) are
drawn; a first batch is cut (with faults, maybe), fetched whole and its
documents decoded in a drawn order (a page before its payout, an older
page before a newer one), and, as drawn, booked as each is decoded (a
payout reconciled against some of its lines; a line for a payment our
books have not caught up with waits) or left for the actions, with the
payments' own news.
The PSP account pays out into an account at the fake bank, read from the
start (docs/design-payments.md §7, the bank statement); each cut's first
credit may carry drawn bank faults.
Actions: run one delivery; the worker catches up; crash inside a local
step before its commit (a settlement or bank step's above all, while one
is due), or around an effect's call (a settlement or bank read among
them); a handled fact met again by its consumer (a settlement or bank
step's above all); the PSP sends every event again; the clock moves, or
passes the settlement interval; the PSP cuts a settlement, some batches
with faults; a settlement read fails; the bank books its day; a bank read
fails; a person links a credit to a payout on the staff page, twice or
after the rule's own match (the model says which links are taken).

After every action, the rules in payment_checks.py, settlement's and the
bank's among them. After draining with faults off, one last clean cut and
the bank's last day: every payment completed (or, with no duplicate
guard, with a person), and everything the fake settled booked once, or
the exception its fault calls for, with `psp_clearing` holding exactly
what the fake has not paid out; every bank transaction stored once, our
`bank` equal to the fake bank's balance, and each payout's credit matched
unless its fault hid the reference or a person linked one of the two
elsewhere.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta

from fuzz_check import replay, replay_postgresql
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from messaging_kit.outcome import Failed
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, has_row, one_row, one_value

from mor.audit import Actor, ActorKind
from mor.bank.accounts import create_bank_account, set_payout_destination
from mor.bank.entries import Pair
from mor.bank.fetch import start_reading
from mor.bank.matching import Linked, NotLinkable, link, lock_bank_account
from mor.bank.port import BankProvider
from mor.bank.review import entries_of, linkable_payouts
from mor.db.connect import Connection, connect
from mor.dev_vendors.bank import BANK_FAULTS, BankFault, ListFault
from mor.dev_vendors.psp import CUT_FAULTS, CutFault
from mor.ids import (
    ActorId,
    BankAccountId,
    BankEntryId,
    CheckoutSessionId,
    SettlementPayoutId,
)
from mor.messaging.delivery import (
    Candidate,
)
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName, Effect, Local, consumer_kind
from mor.messaging.worker import find_candidates, run_one
from mor.money.currency import Currency
from mor.payments.flow import Paying, pay
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.settlement.fetch import start_settlement_reading
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.payment_checks import (
    Handled,
    catch_up,
    check_bank_drained,
    check_bank_matches,
    check_drained,
    check_every_action,
    check_settlement_drained,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
)
from tests.flow.run_rng import run_rngs
from tests.helpers import (
    ENV,
    TEST_URL,
    VENDOR_TIMEOUT,
    crash_around_a_call,
    empty_tables,
    wire,
)
from tests.payments.support import (
    ACTOR,
    SGD_PRICE,
    Wiring,
    make_shop,
    quoted_session,
)
from tests.run_clock import RUN_START, check_moments


@dataclass(frozen=True)
class _ArrivalOrders:
    line_first: bool
    older_page_first: bool
    open_while_arriving: bool


@dataclass(frozen=True, kw_only=True)
class _Reached:
    booked_lines: int
    payout_booked: bool
    balanced: bool
    net_off: bool
    counted: bool
    credit_matched: bool
    credit_unmatched: bool


@dataclass(frozen=True)
class _BankPage:
    """What the staff page offers a person: the credits nothing explains
    and the payouts not matched yet."""

    entries: list[BankEntryId]
    payouts: list[SettlementPayoutId]


@dataclass(frozen=True)
class _ExceptionKind:
    kind: str


@dataclass(frozen=True)
class _SessionCount:
    state: str
    sessions: int


T0 = RUN_START
READ_FAULTS = ("fail_500", "fail_500_after_work", "timeout_after_work")
BANK_READ_FAULTS: tuple[ListFault, ...] = ("fail_500", "timeout")
BANK = "bank-sgd"
PERSON = Actor(ActorKind.STAFF, ActorId("settlement-fuzzer"))
ENTRIES_SHOWN = 100
SETTLEMENT_STEPS = (
    ConsumerName.SETTLEMENT_LINE_BOOK,
    ConsumerName.SETTLEMENT_PAYOUT_BOOK,
    ConsumerName.SETTLEMENT_PAYOUT_RECONCILE,
    ConsumerName.BANK_INBOX_DECODE,
    ConsumerName.BANK_ENTRY_MATCH,
)

MILESTONES = (
    "a settled line booked",
    "a payout booked",
    "a line waited for its order",
    "several lines booked",
    "crash in settlement_line_book",
    "crash in settlement_payout_book",
    "crash in settlement_payout_reconcile",
    "crash in psp_inbox_decode",
    "crash around a settlement read",
    "met again: settlement_line_book",
    "met again: settlement_payout_book",
    "met again: settlement_payout_reconcile",
    "met again: psp_inbox_decode",
    "exception: unknown_reference",
    "exception: amount_differs",
    "exception: settled_twice",
    "exception: unknown_type",
    # The orders design-payments.md §7 must take, seen while
    # they last, and what reconciling ends in.
    "a line stored before its payout",
    "an older page stored before a newer one",
    "a payout open while its lines arrive",
    "a payout balanced",
    "a payout open: its net is off",
    "a balance transfer counted",
    # The bank (design-payments.md §7, the bank statement).
    "a credit matched to its payout",
    "a credit left for a person",
    "a credit in suspense before its payout",
    "crash in bank_entry_match",
    "crash in bank_inbox_decode",
    "crash around a bank read",
    "met again: bank_entry_match",
    "met again: bank_inbox_decode",
    # A person on the staff page.
    "a person linked a credit",
    "a link refused: sent twice",
    "a link refused: the credit was linked",
    "a link refused: the payout was linked",
    "a link refused: the rule matched first",
)
TALLY: Counter[str] = Counter()


class SettlementFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.now = T0
        self.rng: random.Random  # drawn by the run's first action
        self.bank_id: BankAccountId  # opened by the run's first action
        # What a person linked, as the machine saw it accepted.
        self.links: dict[BankEntryId, SettlementPayoutId] = {}
        wired = wire(TEST_URL, lambda: self.now, lambda: self.rng)
        self.network = wired.network
        self.http = wired.http
        self.control = wired.control
        self.worker: Connection = self.run(connect(TEST_URL))
        self.sessions: list[CheckoutSessionId] = []
        self.guard = DuplicateGuard.VENDOR_CONSTRAINT
        self.settlement_interval = timedelta(hours=1)
        self.met: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.sessions:
                reach.record(TALLY, self.run(self._reached()))
                self.run(self._drain_and_check())
        finally:
            self.run(self.http.aclose())
            self.run(self.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- the deep start --------------------------------------------------

    @initialize(
        rng=run_rngs(),
        status_mode=strategies.sampled_from(list(StatusMode)),
        capture_mode=strategies.sampled_from(list(CaptureMode)),
        guard=strategies.sampled_from(
            (DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE)
        ),
        settlement_mode=strategies.sampled_from(list(SettlementMode)),
        booked=strategies.lists(strategies.booleans(), min_size=1, max_size=3),
        first_cut=strategies.lists(
            strategies.sampled_from(CUT_FAULTS), max_size=2, unique=True
        ),
        first_bank_faults=strategies.lists(
            strategies.sampled_from(BANK_FAULTS), max_size=2, unique=True
        ),
        book_first_cut=strategies.booleans(),
        decode_order=strategies.randoms(use_true_random=False),
        bank_first=strategies.booleans(),
        cut_apart=strategies.booleans(),
        match_left_due=strategies.booleans(),
    )
    def approved_payments(
        self,
        rng: random.Random,
        status_mode: StatusMode,
        capture_mode: CaptureMode,
        guard: DuplicateGuard,
        settlement_mode: SettlementMode,
        booked: list[bool],
        first_cut: list[CutFault],
        first_bank_faults: list[BankFault],
        book_first_cut: bool,
        decode_order: random.Random,
        bank_first: bool,
        cut_apart: bool,
        match_left_due: bool,
    ) -> None:
        """A session per entry of `booked`, each approved at the PSP, and
        caught up in our books where its entry says so; then a first cut,
        fetched whole and decoded in a drawn order, and booked as it is
        decoded if drawn so: the orders a payout and its pages arrive in
        come from the start, not from luck in the actions
        (design-payments.md §7). The bank books its day and is read (its
        pages stored, not decoded) before the PSP's report is fetched or
        after, as drawn: a credit can come before its payout. With `cut_apart`
        each session our books caught up with is cut on its own, so several
        payouts and credits are open at once; with `match_left_due` a bank
        read last is decoded, and the rule's match waits for the actions."""
        self.rng = rng
        self.guard = guard

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.control,
                Wiring(
                    status_mode=status_mode,
                    capture_mode=capture_mode,
                    guard=guard,
                    settlement_mode=settlement_mode,
                ),
                self.rng,
            )
            self.settlement_interval = shop.account.settlement_interval
            async with await connect(TEST_URL) as conn, transaction(conn):
                await start_settlement_reading(
                    conn, shop.account.id, ACTOR, self.now, self.rng
                )
                bank = await create_bank_account(
                    conn,
                    BANK,
                    BankProvider.FAKE,
                    ProviderAccountKind.FAKE,
                    f"http://mor/_fake/bank/{BANK}",
                    "FAKE-SGD-0001",
                    Currency.SGD,
                    self.now,
                    self.rng,
                    VENDOR_TIMEOUT,
                    self.settlement_interval,
                )
                self.bank_id = bank.id
                await set_payout_destination(conn, shop.account.id, bank, self.now)
                await start_reading(conn, bank.id, ACTOR, self.now, self.rng)
            opened = await self.control.post(
                f"http://mor/_fake/bank/{BANK}/setup", json={"currency": "SGD"}
            )
            assert opened.status_code == 204, opened.text
            pointed = await self.control.post(
                f"http://mor/_fake/bank/{BANK}/destinations",
                json={"psp_account": shop.account.name},
            )
            assert pointed.status_code == 204, pointed.text
            for caught_up in booked:
                quoted = await quoted_session(
                    TEST_URL, shop.merchant_id, SGD_PRICE, self.rng, self.now
                )
                async with await connect(TEST_URL) as conn, transaction(conn):
                    paid = await pay(
                        conn,
                        quoted.session_id,
                        quoted.option,
                        "card",
                        "http://mor/c/back",
                        ACTOR,
                        self.now,
                        self.rng,
                    )
                assert isinstance(paid, Paying), paid
                await catch_up(self.worker, self.http, self.now, self.rng)
                # The payment waits on the buyer.
                waiting_id = await one_value(
                    self.worker,
                    "SELECT id FROM fake_vendor.psp_fake_payment"
                    " WHERE reference = %(reference)s"
                    " AND status = 'requires_action' ORDER BY id LIMIT 1",
                    {"reference": str(paid.attempt_id)},
                    str,
                )
                response = await self.control.post(
                    f"http://mor/_fake/psp/acct/payments/{waiting_id}/release",
                    json={"outcome": "paid", "push": "once"},
                )
                assert response.status_code == 200, response.text
                if caught_up:
                    await self._books_catch_up()
                self.sessions.append(quoted.session_id)
                if cut_apart and len(self.sessions) < len(booked):
                    await self._cut([], [])
            await self._cut(first_cut, first_bank_faults)
            # Both readers' next looks come due.
            self.now += self.settlement_interval
            if bank_first:
                await self._book_at_bank()
                await self._fetch_only(ConsumerName.BANK_STATEMENT_FETCH)
                await self._run_only(ConsumerName.BANK_INBOX_DECODE)
                await self._run_only(ConsumerName.BANK_ENTRY_MATCH)
                if await self._credit_before_payout():
                    self.met.add("a credit in suspense before its payout")
            await self._fetch_only(ConsumerName.PSP_SETTLEMENT_FETCH)
            await self._decode_in_order(decode_order, book_first_cut)
            if not bank_first:
                await self._book_at_bank()
                await self._fetch_only(ConsumerName.BANK_STATEMENT_FETCH)
                if match_left_due:
                    await self._run_only(ConsumerName.BANK_INBOX_DECODE)

        self.run(step())

    # --- actions ---------------------------------------------------------

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        candidate = self._draw(data, None)
        if candidate is None:
            return
        result = self.run(
            run_one(self.worker, self.http, ENV, candidate, self.now, self.rng)
        )
        assert not isinstance(result, Failed), result

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(catch_up(self.worker, self.http, self.now, self.rng))

    @rule(data=strategies.data())
    def crash_inside_a_local_step(self, data: strategies.DataObject) -> None:
        candidate = self._draw(data, Local)
        if candidate is None:
            return
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.now, self.rng))

    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_around_an_effects_call(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        candidate = self._draw(data, Effect)
        if candidate is None:
            return
        if candidate.consumer == ConsumerName.PSP_SETTLEMENT_FETCH:
            self.met.add("crash around a settlement read")
        if candidate.consumer == ConsumerName.BANK_STATEMENT_FETCH:
            self.met.add("crash around a bank read")
        self.run(
            crash_around_a_call(
                candidate, with_call, self.http, self.network, self.now, self.rng
            )
        )

    @precondition(lambda self: self.run(self._settlement_steps_due()) != [])
    @rule(data=strategies.data())
    def crash_inside_a_settlement_step(self, data: strategies.DataObject) -> None:
        """Only drawn while one is due: booking a line or a payout is a
        short moment among many deliveries."""
        candidate = data.draw(
            strategies.sampled_from(self.run(self._settlement_steps_due()))
        )
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.now, self.rng))

    @precondition(lambda self: self.run(self._settlement_steps_handled()) != [])
    @rule(data=strategies.data())
    def a_settlement_step_meets_its_fact_again(
        self, data: strategies.DataObject
    ) -> None:
        handled = self.run(self._settlement_steps_handled())
        chosen = data.draw(strategies.sampled_from(handled))
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.now, self.rng))

    @rule(data=strategies.data())
    def a_consumer_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        """See payment_checks.meet_again."""
        handled = self.run(handled_locally(self.worker))
        if not handled:
            return
        chosen = data.draw(strategies.sampled_from(handled))
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.now, self.rng))

    @rule()
    def the_psp_sends_everything_again(self) -> None:
        response = self.run(
            self.control.post(
                "http://mor/_fake/psp/acct/events/redeliver", json={"all": True}
            )
        )
        assert response.status_code == 200

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    @rule()
    def clock_passes_the_settlement_interval(self) -> None:
        """The account's next look for settlement comes due."""
        self.now += self.settlement_interval

    @rule(
        faults=strategies.lists(
            strategies.sampled_from(CUT_FAULTS), max_size=2, unique=True
        ),
        bank_faults=strategies.lists(
            strategies.sampled_from(BANK_FAULTS), max_size=2, unique=True
        ),
    )
    def the_psp_cuts_a_settlement(
        self, faults: list[CutFault], bank_faults: list[BankFault]
    ) -> None:
        self.run(self._cut(faults, bank_faults))

    @rule()
    def the_bank_books_its_day(self) -> None:
        self.run(self._book_at_bank())

    @precondition(lambda self: self.run(self._bank_faults_waiting()) == 0)
    @rule(fault=strategies.sampled_from(BANK_READ_FAULTS))
    def a_bank_read_fails(self, fault: ListFault) -> None:
        response = self.run(
            self.control.post(
                "http://mor/_fake/bank/faults", json={"account": BANK, "fault": fault}
            )
        )
        assert response.status_code == 204, response.text

    @precondition(lambda self: self.run(self._faults_waiting()) < 2)
    @rule(fault=strategies.sampled_from(READ_FAULTS))
    def a_settlement_read_fails(self, fault: str) -> None:
        response = self.run(
            self.control.post(
                "http://mor/_fake/psp/faults",
                json={"account": "acct", "operation": "settlements", "fault": fault},
            )
        )
        assert response.status_code == 204, response.text

    @precondition(lambda self: self.run(self._page_offers(1, 1)))
    @rule(data=strategies.data(), twice=strategies.booleans())
    def a_person_links_a_credit(self, data: strategies.DataObject, twice: bool) -> None:
        """A person opens the bank page and links a credit it offers to a
        payout it offers, right or wrong; the form may go out twice."""
        page = self.run(self._bank_page())
        sent = Pair(
            data.draw(strategies.sampled_from(page.entries)),
            data.draw(strategies.sampled_from(page.payouts)),
        )
        self.run(self._send_link(sent))
        if twice:
            self.run(self._send_link(sent))

    @precondition(lambda self: self.run(self._page_offers(1, 2)))
    @rule(data=strategies.data())
    def a_person_links_one_credit_to_two_payouts(
        self, data: strategies.DataObject
    ) -> None:
        """Two forms from one page, the second stale by then."""
        page = self.run(self._bank_page())
        entry = data.draw(strategies.sampled_from(page.entries))
        payouts = data.draw(strategies.permutations(page.payouts))
        self.run(self._send_link(Pair(entry, payouts[0])))
        self.run(self._send_link(Pair(entry, payouts[1])))

    @precondition(lambda self: self.run(self._page_offers(2, 1)))
    @rule(data=strategies.data())
    def a_person_links_two_credits_to_one_payout(
        self, data: strategies.DataObject
    ) -> None:
        """Two forms from one page, the second stale by then."""
        page = self.run(self._bank_page())
        entries = data.draw(strategies.permutations(page.entries))
        payout = data.draw(strategies.sampled_from(page.payouts))
        self.run(self._send_link(Pair(entries[0], payout)))
        self.run(self._send_link(Pair(entries[1], payout)))

    @precondition(lambda self: self.run(self._a_match_is_due_on_the_page()))
    @rule(data=strategies.data())
    def the_rule_matches_while_a_person_reads_the_page(
        self, data: strategies.DataObject
    ) -> None:
        """Only drawn while the rule's match is due: a short moment."""
        page = self.run(self._bank_page())
        sent = Pair(
            data.draw(strategies.sampled_from(page.entries)),
            data.draw(strategies.sampled_from(page.payouts)),
        )
        self.run(self._run_only(ConsumerName.BANK_ENTRY_MATCH))
        self.run(self._send_link(sent))

    # --- checks ----------------------------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        self.run(replay_postgresql.trace_state_async(self.worker))

    @invariant()
    def the_payment_rules_hold(self) -> None:
        self.run(check_every_action(self.worker))
        self.run(check_bank_matches(self.worker, self.links))

    @invariant()
    def note_lines_waiting(self) -> None:
        """Not a rule: a waiting line is a moment, seen only while it lasts."""
        if self.run(self._lines_waiting()):
            self.met.add("a line waited for its order")

    @invariant()
    def note_a_credit_waiting_for_its_payout(self) -> None:
        """Not a rule: a credit read before its payout report is a moment."""
        if self.run(self._credit_before_payout()):
            self.met.add("a credit in suspense before its payout")

    @invariant()
    def note_arrival_orders(self) -> None:
        """Not a rule: the orders lines and payouts arrive in, seen while
        they last."""
        self.met |= self.run(self._arrival_orders())

    # --- helpers ---------------------------------------------------------

    def _draw(
        self, data: strategies.DataObject, kind: type[Local] | type[Effect] | None
    ) -> Candidate | None:
        found = self.run(find_candidates(self.worker, self.now, 50))
        if kind is not None:
            found = [c for c in found if isinstance(consumer_kind(c.consumer), kind)]
        if not found:
            return None
        return data.draw(strategies.sampled_from(found))

    async def _bank_page(self) -> _BankPage:
        entries: list[BankEntryId] = []
        for entry in await entries_of(self.worker, self.bank_id, ENTRIES_SHOWN):
            if entry.payout is None and entry.amount_minor > 0:
                entries.append(entry.id)
        payouts: list[SettlementPayoutId] = []
        for payout in await linkable_payouts(self.worker, self.bank_id):
            payouts.append(payout.id)
        return _BankPage(entries, payouts)

    async def _page_offers(self, entries: int, payouts: int) -> bool:
        """At least that many of each."""
        page = await self._bank_page()
        return len(page.entries) >= entries and len(page.payouts) >= payouts

    async def _a_match_is_due_on_the_page(self) -> bool:
        for candidate in await self._settlement_steps_due():
            if candidate.consumer == ConsumerName.BANK_ENTRY_MATCH:
                return await self._page_offers(1, 1)
        return False

    async def _matches(self) -> list[Pair]:
        return await fetch_all(
            self.worker,
            "SELECT entry_id, payout_id FROM bank_match ORDER BY entry_id, payout_id",
            {},
            Pair,
        )

    async def _send_link(self, sent: Pair) -> None:
        """The form sent. The model: taken exactly when nothing has matched
        the credit or the payout yet; refused, it changes nothing."""
        before = await self._matches()
        refusals: set[str] = set()
        for matched in before:
            if matched.entry_id != sent.entry_id and (
                matched.payout_id != sent.payout_id
            ):
                continue
            if matched.entry_id not in self.links:
                refusals.add("a link refused: the rule matched first")
            elif matched == sent:
                refusals.add("a link refused: sent twice")
            elif matched.entry_id == sent.entry_id:
                refusals.add("a link refused: the credit was linked")
            else:
                refusals.add("a link refused: the payout was linked")
        async with await connect(TEST_URL) as conn, transaction(conn):
            account = await lock_bank_account(conn, self.bank_id)
            result = await link(
                conn,
                account,
                sent.entry_id,
                sent.payout_id,
                PERSON,
                self.now,
                self.rng,
            )
        match result:
            case Linked():
                assert refusals == set(), (sent, refusals)
                self.links[sent.entry_id] = sent.payout_id
                self.met.add("a person linked a credit")
            case NotLinkable():
                assert refusals != set(), (sent, result)
                assert await self._matches() == before
                self.met |= refusals

    async def _books_catch_up(self) -> None:
        """Our side of the payment, through to its order and invoice: what
        is due now. A polled account's look is due later, so the clock
        passes its interval first."""
        self.now += timedelta(minutes=1)
        await catch_up(self.worker, self.http, self.now, self.rng)

    async def _fetch_only(self, reader: ConsumerName) -> None:
        """Only that reader's looks, until none is due: every document
        stored, none decoded."""
        for _ in range(50):
            ran = False
            for candidate in await find_candidates(self.worker, self.now, 50):
                if candidate.consumer == reader:
                    result = await run_one(
                        self.worker, self.http, ENV, candidate, self.now, self.rng
                    )
                    assert not isinstance(result, Failed), result
                    ran = True
            if not ran:
                return
        raise AssertionError("the reading never finished")

    async def _run_only(self, consumer: ConsumerName) -> None:
        """That consumer's deliveries due now, once each."""
        for candidate in await find_candidates(self.worker, self.now, 50):
            if candidate.consumer == consumer:
                result = await run_one(
                    self.worker, self.http, ENV, candidate, self.now, self.rng
                )
                assert not isinstance(result, Failed), result

    async def _decode_in_order(self, order: random.Random, book: bool) -> None:
        """Each stored document decoded in the drawn order; with `book`, the
        settlement steps it leads to run before the next is decoded, so a
        payout is reconciled against some of its lines."""
        for _ in range(50):
            decodes: list[Candidate] = []
            for candidate in await find_candidates(self.worker, self.now, 50):
                if candidate.consumer == ConsumerName.PSP_INBOX_DECODE:
                    decodes.append(candidate)
            if not decodes:
                return
            chosen = order.choice(decodes)
            result = await run_one(
                self.worker, self.http, ENV, chosen, self.now, self.rng
            )
            assert not isinstance(result, Failed), result
            if book:
                await self._book_settlement()
            self.met |= await self._arrival_orders()
        raise AssertionError("the decoding never finished")

    async def _book_settlement(self) -> None:
        """The settlement steps due now, once each: nothing else runs, so a
        line whose payment is not in our books yet waits."""
        for candidate in await self._settlement_steps_due():
            result = await run_one(
                self.worker, self.http, ENV, candidate, self.now, self.rng
            )
            assert not isinstance(result, Failed), result
        if await self._lines_waiting():
            self.met.add("a line waited for its order")

    async def _settlement_steps_due(self) -> list[Candidate]:
        found: list[Candidate] = []
        for candidate in await find_candidates(self.worker, self.now, 50):
            if candidate.consumer in SETTLEMENT_STEPS:
                found.append(candidate)
        return found

    async def _settlement_steps_handled(self) -> list[Handled]:
        found: list[Handled] = []
        for handled in await handled_locally(self.worker):
            if ConsumerName(handled.consumer) in SETTLEMENT_STEPS:
                found.append(handled)
        return found

    async def _cut(self, faults: list[CutFault], bank_faults: list[BankFault]) -> None:
        response = await self.control.post(
            "http://mor/_fake/psp/acct/settlements",
            json={"faults": faults, "bank_faults": bank_faults},
        )
        assert response.status_code == 200, response.text

    async def _book_at_bank(self) -> None:
        response = await self.control.post(f"http://mor/_fake/bank/{BANK}/book")
        assert response.status_code == 200, response.text

    async def _bank_faults_waiting(self) -> int:
        return await one_value(
            self.worker,
            "SELECT count(*) FROM fake_vendor.bank_fake_scripted",
            {},
            int,
        )

    async def _credit_before_payout(self) -> bool:
        """A stored credit whose payout the fake made but our books have
        not read yet."""
        return await has_row(
            self.worker,
            """
            SELECT 1 FROM bank_entry e
            JOIN fake_vendor.bank_fake_transaction t
              ON t.transaction_id = e.vendor_entry_id
            WHERE t.payout_id IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM settlement_payout p
                              WHERE p.vendor_payout_id = t.payout_id)
            LIMIT 1
            """,
            {},
        )

    async def _faults_waiting(self) -> int:
        return await one_value(
            self.worker,
            "SELECT count(*) FROM fake_vendor.psp_fake_fault_next",
            {},
            int,
        )

    async def _lines_waiting(self) -> bool:
        return await has_row(
            self.worker,
            "SELECT 1 FROM settlement_line WHERE state = 'waiting' LIMIT 1",
            {},
        )

    async def _arrival_orders(self) -> set[str]:
        seen: set[str] = set()
        orders = await one_row(
            self.worker,
            """
            SELECT
              EXISTS (SELECT 1 FROM settlement_line l WHERE NOT EXISTS (
                SELECT 1 FROM settlement_payout p
                WHERE p.account_id = l.account_id
                  AND p.vendor_payout_id = l.vendor_payout_id)) AS line_first,
              -- Pages come newest first: an older line stored first came on
              -- a later page decoded before an earlier one.
              EXISTS (SELECT 1
                FROM settlement_line older
                JOIN fake_vendor.psp_fake_settlement_line fo
                  ON fo.id = older.vendor_line_id
                JOIN settlement_line newer
                  ON newer.account_id = older.account_id
                 AND newer.vendor_payout_id = older.vendor_payout_id
                JOIN fake_vendor.psp_fake_settlement_line fn
                  ON fn.id = newer.vendor_line_id
                JOIN psp_account a ON a.id = older.account_id
                WHERE a.settlement_mode = 'api'
                  AND fo.seq < fn.seq AND older.id < newer.id) AS older_page_first,
              EXISTS (SELECT 1 FROM settlement_payout p
                JOIN fake_vendor.psp_fake_settlement_batch f
                  ON f.id = p.vendor_payout_id
                WHERE p.reconciliation = 'open' AND f.fault IS NULL
                  AND (SELECT count(*) FROM settlement_line l
                       WHERE l.account_id = p.account_id
                         AND l.vendor_payout_id = p.vendor_payout_id)
                    < (SELECT count(*) FROM fake_vendor.psp_fake_settlement_line fl
                       WHERE fl.batch_id = f.id)) AS open_while_arriving
            """,
            {},
            _ArrivalOrders,
        )
        if orders.line_first:
            seen.add("a line stored before its payout")
        if orders.older_page_first:
            seen.add("an older page stored before a newer one")
        if orders.open_while_arriving:
            seen.add("a payout open while its lines arrive")
        return seen

    async def _reached(self) -> set[str]:
        reached = set(self.met & set(MILESTONES))
        found = await one_row(
            self.worker,
            """
            SELECT
              (SELECT count(*) FROM settlement_line WHERE state = 'booked')
                AS booked_lines,
              EXISTS (SELECT 1 FROM settlement_payout WHERE booked_at IS NOT NULL)
                AS payout_booked,
              EXISTS (SELECT 1 FROM settlement_payout
                      WHERE reconciliation = 'balanced') AS balanced,
              EXISTS (SELECT 1 FROM settlement_payout p
                      JOIN fake_vendor.psp_fake_settlement_batch f
                        ON f.id = p.vendor_payout_id
                      WHERE p.reconciliation = 'open' AND f.fault = 'net_differs')
                AS net_off,
              EXISTS (SELECT 1 FROM settlement_line WHERE state = 'counted')
                AS counted,
              EXISTS (SELECT 1 FROM bank_match) AS credit_matched,
              EXISTS (SELECT 1 FROM bank_entry e WHERE e.amount_minor > 0
                      AND NOT EXISTS (SELECT 1 FROM bank_match m
                                      WHERE m.entry_id = e.id))
                AS credit_unmatched
            """,
            {},
            _Reached,
        )
        booked_lines = found.booked_lines
        payout_booked = found.payout_booked
        balanced = found.balanced
        net_off = found.net_off
        counted = found.counted
        if booked_lines >= 1:
            reached.add("a settled line booked")
        if booked_lines >= 2:
            reached.add("several lines booked")
        if payout_booked:
            reached.add("a payout booked")
        if balanced:
            reached.add("a payout balanced")
        if net_off:
            reached.add("a payout open: its net is off")
        if counted:
            reached.add("a balance transfer counted")
        if found.credit_matched:
            reached.add("a credit matched to its payout")
        if found.credit_unmatched:
            reached.add("a credit left for a person")
        exceptions = await fetch_all(
            self.worker,
            "SELECT DISTINCT kind::text AS kind FROM settlement_exception"
            " ORDER BY kind",
            {},
            _ExceptionKind,
        )
        for exception in exceptions:
            reached.add(f"exception: {exception.kind}")
        return reached & set(MILESTONES)

    async def _drain_and_check(self) -> None:
        # Faults off: a read scripted to fail and not yet tried goes.
        async with transaction(self.worker):
            await self.worker.execute(
                """
                WITH faults AS (
                  SELECT seq FROM fake_vendor.psp_fake_fault_next
                  ORDER BY seq FOR UPDATE
                )
                DELETE FROM fake_vendor.psp_fake_fault_next f
                USING faults WHERE f.seq = faults.seq
                """
            )
            await self.worker.execute(
                """
                WITH scripted AS (
                  SELECT account FROM fake_vendor.bank_fake_scripted
                  ORDER BY account FOR UPDATE
                )
                DELETE FROM fake_vendor.bank_fake_scripted s
                USING scripted WHERE s.account = scripted.account
                """
            )
        await self.control.post(
            "http://mor/_fake/psp/acct/events/redeliver", json={"all": False}
        )
        for _ in range(20):
            self.now += timedelta(minutes=5)
            await catch_up(self.worker, self.http, self.now, self.rng)
        # One last cut with no faults, so every run settles what it took,
        # and the bank's last day, so every credit is read.
        await self._cut([], [])
        await self._book_at_bank()
        for _ in range(3):
            self.now += self.settlement_interval
            await catch_up(self.worker, self.http, self.now, self.rng)
        await check_every_action(self.worker)
        await check_drained(self.worker)
        await check_settlement_drained(self.worker)
        await check_bank_matches(self.worker, self.links)
        await check_bank_drained(self.worker, self.links)
        counts = await fetch_all(
            self.worker,
            "SELECT s.state::text AS state, count(*) AS sessions"
            " FROM checkout_session s"
            " GROUP BY s.state ORDER BY s.state",
            {},
            _SessionCount,
        )
        states = {count.state: count.sessions for count in counts}
        assert sum(states.values()) == len(self.sessions)
        if self.guard == DuplicateGuard.VENDOR_CONSTRAINT:
            assert states == {"completed": len(self.sessions)}, states
        await check_moments(self.worker, T0, self.now)
        await replay_postgresql.trace_state_async(self.worker)


def test_settlement_books_each_line_once_through_crashes_and_faults(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    replay.run_machine(
        SettlementFlow,
        settings(max_examples=examples(hypothesis_profile, 30), deadline=None),
    )
    reach.finish("settlement-flow", MILESTONES, TALLY)
