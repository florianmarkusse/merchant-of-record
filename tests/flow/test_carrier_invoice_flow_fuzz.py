"""A carrier's bills, from the uploaded file to who bears each difference, as a
Hypothesis state machine against mor_test, the fake carrier, the staff pages and the
worker (docs/design-carrier-invoices.md §9, docs/design-architecture.md §10).

The run starts deep: one to three paid orders of one shop, priced below and above the
tax limit and in the carrier's currency, their labels booked but for those whose
booking's answer was lost, so that the carrier bills a label we do not have yet. Its
first bills are cut and wait to be uploaded. Actions: the carrier cuts more, with a
drawn fault; a person uploads a file, new or sent before, or two invoices in one, in
either order; run a delivery; the worker catches up; crash inside a local step; a
handled fact met again; a person decides a difference, or decides it again, the form
sent once or twice; takes an invoice's small ones; links a line, or takes it; a credit
for a charge the merchant bears; a bill in a currency no quote has a rate for; the
clock moves, which sends an unanswered booking again. In one run in three orders are
cancelled, their labels billed or not, in time or too late.

After every action, the rules of carrier_invoice_checks.py and cancel_checks.py, and
each decision is answered as the rule of §6 says. After draining: every invoice
uploaded is stored once as the carrier billed it, every line of a label of ours is
explained, and nothing of a cancelled order is held; then a person takes what is left,
and nothing stays in suspense.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import timedelta

from fuzz_check import replay, rounds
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
from postgresql_kit.rows import one_value
from postgresql_test_kit.digest import table_digests_async

from mor.audit import Actor
from mor.carrier_invoices.records import VarianceBearer
from mor.db.connect import Connection, connect
from mor.dev_vendors.carrier_invoices import InvoiceFault
from mor.ids import CarrierAccountId
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName, Local, consumer_kind
from mor.messaging.worker import find_candidates, run_one
from mor.money.amount import Money
from mor.payments.flow import Paying, pay
from mor.psp.port import CaptureMode, StatusMode
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.cancel_actions import (
    AFTER,
    ASKERS,
    CRASHED,
    After,
    Cancellable,
    ask,
    follow,
    not_asked,
    silent_labels,
)
from tests.flow.cancel_checks import check_cancellations, check_cancelled_drained
from tests.flow.carrier_invoice_actions import (
    CUTS,
    PRICES,
    Case,
    account_base,
    bill_in_won,
    cases,
    cut_bills,
    decide_on,
    link_to,
    lose_a_booking_answer,
    make_billing_account,
    open_lines,
    parcels,
    take_as_ours,
    take_small_ones,
    upload_bills,
)
from tests.flow.carrier_invoice_checks import (
    INVOICE_REACHED,
    Uploaded,
    check_carrier_invoices,
    check_invoices_drained,
    invoices_reached,
)
from tests.flow.payment_checks import (
    StoredDelivery,
    catch_up,
    check_drained,
    check_every_action,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
)
from tests.flow.run_rng import run_rngs
from tests.helpers import ENV, KEYS, TEST_URL, empty_tables, wire
from tests.payments.support import ACTOR, Wiring, make_shop, quoted_session
from tests.run_clock import RUN_START, check_moments


T0 = RUN_START
# The steps of this flow: the others are the shipment fuzzer's to crash.
STEPS = (
    ConsumerName.CARRIER_INVOICE_DECODE,
    ConsumerName.CARRIER_INVOICE_LINE_MATCH,
    ConsumerName.SHIPMENT_CANCEL_REFUND,
)
# `compensable` twice: its extra labels are billed too.
GUARDS = (
    DuplicateGuard.VENDOR_CONSTRAINT,
    DuplicateGuard.COMPENSABLE,
    DuplicateGuard.COMPENSABLE,
)
BEARERS = (VarianceBearer.OURS, VarianceBearer.MERCHANT, VarianceBearer.MERCHANT)
MILESTONES = (
    *INVOICE_REACHED,
    "a file uploaded twice",
    "two invoices in one file",
    "a form sent twice",
    "small ones taken",
    "a charge kept under a credit",
    "a line of no rate",
    "crash in carrier_invoice_decode",
    "crash in carrier_invoice_line_match",
    "met again: carrier_invoice_decode",
    "met again: carrier_invoice_line_match",
    "crash in shipment_cancel_refund",
    "met again: shipment_cancel_refund",
)
TALLY: Counter[str] = Counter()


@dataclass(frozen=True)
class _Order:
    price: Money
    answer_lost: bool  # its booking's, so the carrier has a label we do not


def _expected(case: Case, bearer: VarianceBearer) -> bool | None:
    """Whether §6 lets it be decided so; None where that hangs on the rounding."""
    match bearer:
        case VarianceBearer.OURS:
            return case.others_minor >= 0
        case VarianceBearer.MERCHANT:
            if case.difference_minor < 0 and case.others_minor <= 0:
                return False
            # A few dong are no cent. A larger credit is given back up to the charge.
            if case.difference_minor <= -1_000:
                return True
            if case.others_minor >= 0 and case.difference_minor >= 1_000:
                return True
            return None


class CarrierInvoiceFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.now = T0
        self.rng: random.Random  # drawn by the run's first action
        wired = wire(TEST_URL, lambda: self.now, lambda: self.rng)
        self.http = wired.http
        self.control = wired.control
        self.worker: Connection = self.run(connect(TEST_URL))
        self.account_id: CarrierAccountId | None = None
        self.base = ""
        self.cancels = False
        self.bills: list[Uploaded] = []  # what the carrier cut, sent or not
        self.uploaded: list[Uploaded] = []
        self.met: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.account_id is not None:
                self.run(self._drain_and_check())
        finally:
            self.run(self.http.aclose())
            self.run(self.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- the deep start --------------------------------------------------

    @initialize(
        rng=run_rngs(),
        guard=strategies.sampled_from(GUARDS),
        orders=strategies.lists(
            strategies.builds(
                _Order, strategies.sampled_from(PRICES), strategies.booleans()
            ),
            min_size=1,
            max_size=3,
        ),
        uploaded=strategies.booleans(),
        cancels=strategies.sampled_from((False, False, True)),
    )
    def billed_labels(
        self,
        rng: random.Random,
        guard: DuplicateGuard,
        orders: list[_Order],
        uploaded: bool,
        cancels: bool,
    ) -> None:
        """`uploaded`: the first bills are read before anything else happens, so a
        label not ours yet comes after its line. `cancels`: orders may be cancelled."""
        self.rng = rng
        self.cancels = cancels
        self.base = account_base(guard)

        async def step() -> None:
            shop = await make_shop(
                TEST_URL,
                self.control,
                Wiring(
                    status_mode=StatusMode.PUSH_FAT,
                    capture_mode=CaptureMode.SALE,
                    guard=DuplicateGuard.VENDOR_CONSTRAINT,
                ),
                self.rng,
            )
            self.account_id = await make_billing_account(
                TEST_URL, guard, self.now, self.rng
            )
            for order in orders:
                quoted = await quoted_session(
                    TEST_URL, shop.merchant_id, order.price, self.rng, self.now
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
                await self._catch_up()
                waiting_id = await one_value(
                    self.worker,
                    "SELECT id FROM fake_vendor.psp_fake_payment"
                    " WHERE reference = %(reference)s"
                    " AND status = 'requires_action' ORDER BY id LIMIT 1",
                    {"reference": str(paid.attempt_id)},
                    str,
                )
                if order.answer_lost:
                    await lose_a_booking_answer(self.control)
                response = await self.control.post(
                    f"http://mor/_fake/psp/acct/payments/{waiting_id}/release",
                    json={"outcome": "paid", "push": "once"},
                )
                assert response.status_code == 200, response.text
                await self._catch_up()
            await self._cut(())
            if uploaded:
                for bill in tuple(self.bills):
                    await self._upload([bill])
                await self._catch_up()

        self.run(step())

    # --- actions ---------------------------------------------------------

    @rule(faults=strategies.sampled_from(CUTS))
    def the_carrier_cuts_invoices(self, faults: tuple[InvoiceFault, ...]) -> None:
        self.run(self._cut(faults))

    @precondition(lambda self: self.bills != [])
    @rule(data=strategies.data())
    def a_person_uploads_a_file(self, data: strategies.DataObject) -> None:
        """The oldest not sent yet, or any."""
        waiting = [bill for bill in self.bills if bill not in self.uploaded]
        if waiting and data.draw(strategies.booleans()):
            self.run(self._upload([waiting[0]]))
            return
        self.run(self._upload([data.draw(strategies.sampled_from(self.bills))]))

    @precondition(lambda self: len({bill.number for bill in self.bills}) > 1)
    @rule(data=strategies.data())
    def a_person_uploads_two_invoices_in_one_file(
        self, data: strategies.DataObject
    ) -> None:
        first = data.draw(strategies.sampled_from(self.bills))
        others = [bill for bill in self.bills if bill.number != first.number]
        self.met.add("two invoices in one file")
        self.run(self._upload([first, data.draw(strategies.sampled_from(others))]))

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        found = self.run(find_candidates(self.worker, self.now, 50))
        if not found:
            return
        candidate = data.draw(strategies.sampled_from(found))
        result = self.run(
            run_one(self.worker, self.http, ENV, KEYS, candidate, self.now, self.rng)
        )
        assert not isinstance(result, Failed), result

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(self._catch_up())

    @precondition(lambda self: self.run(self._steps_due()) != [])
    @rule(data=strategies.data())
    def crash_inside_a_local_step(self, data: strategies.DataObject) -> None:
        candidate = data.draw(strategies.sampled_from(self.run(self._steps_due())))
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.now, self.rng))

    @precondition(lambda self: self.run(self._steps_handled()) != [])
    @rule(data=strategies.data())
    def a_consumer_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        """See payment_checks.meet_again."""
        chosen = data.draw(strategies.sampled_from(self.run(self._steps_handled())))
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.now, self.rng))

    @precondition(lambda self: self.run(cases(self.worker)) != [])
    @rule(
        data=strategies.data(),
        bearer=strategies.sampled_from(BEARERS),
        twice=strategies.booleans(),
    )
    def a_person_decides(
        self, data: strategies.DataObject, bearer: VarianceBearer, twice: bool
    ) -> None:
        case = data.draw(strategies.sampled_from(self.run(cases(self.worker))))
        self.run(self._decide(case, bearer, twice))

    @precondition(lambda self: self.run(cases(self.worker)) != [])
    @rule(data=strategies.data(), up_to=strategies.sampled_from(("1000", "9000000")))
    def a_person_takes_the_small_ones(
        self, data: strategies.DataObject, up_to: str
    ) -> None:
        case = data.draw(strategies.sampled_from(self.run(cases(self.worker))))
        if self.run(take_small_ones(self.control, case, up_to)):
            self.met.add("small ones taken")

    @precondition(lambda self: self.run(open_lines(self.worker)) != [])
    @rule(data=strategies.data(), linked=strategies.booleans())
    def a_person_explains_a_line(
        self, data: strategies.DataObject, linked: bool
    ) -> None:
        """Linked to any shipment, its own or not, or taken as ours, once and for
        good."""
        line = data.draw(strategies.sampled_from(self.run(open_lines(self.worker))))
        found = self.run(parcels(self.worker))
        if linked and found:
            parcel = data.draw(strategies.sampled_from(found))
            note = self.run(link_to(self.control, line, parcel.id))
        else:
            note = self.run(take_as_ours(self.control, line))
        if note in ("linked", "taken as ours"):
            again = self.run(take_as_ours(self.control, line))
            assert "explained already" in again, (line, note, again)

    @precondition(lambda self: self.run(self._charges()) != [])
    @rule(data=strategies.data())
    def a_charge_is_borne_and_credited(self, data: strategies.DataObject) -> None:
        """One rule walks it all: the merchant bears a charge, the carrier credits
        its newest invoice, the merchant is given that back, and the charge cannot
        be taken from under it. Apart, its steps hardly ever line up."""
        charge = data.draw(strategies.sampled_from(self.run(self._charges())))

        async def step() -> None:
            if charge.borne_minor == 0:
                await self._decide(charge, VarianceBearer.MERCHANT, False)
            known = [case.id for case in await cases(self.worker)]
            for bill in await self._cut(("credit_note",)):
                await self._upload([bill])
            await self._catch_up()
            for new in await cases(self.worker):
                if new.id in known or new.shipment_id != charge.shipment_id:
                    continue
                # As it is now: the credit before it may have used up the charge.
                for case in await cases(self.worker):
                    if case.id == new.id:
                        await self._decide(case, VarianceBearer.MERCHANT, False)
            for case in await cases(self.worker):
                if case.id == charge.id:
                    note = await self._decide(case, VarianceBearer.OURS, False)
                    if "decide that credit again first" in note:
                        self.met.add("a charge kept under a credit")

        self.run(step())

    @precondition(lambda self: "a line of no rate" not in self.met)
    @rule(data=strategies.data())
    def a_bill_comes_in_won(self, data: strategies.DataObject) -> None:
        labelled = [p for p in self.run(parcels(self.worker)) if p.tracking_number]
        if not labelled:
            return
        tracking_number = data.draw(strategies.sampled_from(labelled)).tracking_number
        assert tracking_number is not None
        self.met.add("a line of no rate")
        self.run(self._upload([bill_in_won("KR1", tracking_number, self.now)]))

    @precondition(lambda self: self.run(self._to_cancel()) != [])
    @rule(
        data=strategies.data(),
        actor=strategies.sampled_from(ASKERS),
        after=strategies.sampled_from(AFTER),
    )
    def an_order_is_cancelled(
        self, data: strategies.DataObject, actor: Actor, after: After
    ) -> None:
        """Its label billed or not. `after`: what the worker does next."""
        order = data.draw(strategies.sampled_from(self.run(self._to_cancel())))
        self.run(self._cancel(order, actor, after))

    @precondition(lambda self: self.run(self._silent()) != [])
    @rule(data=strategies.data(), looked=strategies.booleans())
    def an_order_is_cancelled_too_late(
        self, data: strategies.DataObject, looked: bool
    ) -> None:
        """Its lines wait for the carrier's answer, and then clear as ever."""
        order = data.draw(strategies.sampled_from(self.run(self._silent())))

        async def step() -> None:
            scanned = await self.control.post(
                f"{self.base}/events/release",
                json={"tracking_number": order.tracking_number},
            )
            assert scanned.status_code == 200, scanned.text
            await self._cancel(order, ASKERS[0], "looked" if looked else "nothing")

        self.run(step())

    @rule(minutes=strategies.sampled_from((0, 1, 5, 60, 24 * 60)))
    def clock_moves(self, minutes: int) -> None:
        self.now += timedelta(minutes=minutes)

    # --- checks ----------------------------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        if replay.tracing():
            replay.write_table_digests(self.run(table_digests_async(self.worker)))

    @invariant()
    def the_ledger_says_what_the_rows_do(self) -> None:
        self.run(check_carrier_invoices(self.worker))
        self.run(check_cancellations(self.worker))

    # --- helpers ---------------------------------------------------------

    async def _catch_up(self) -> None:
        await catch_up(self.worker, self.http, self.now, self.rng)

    async def _to_cancel(self) -> list[Cancellable]:
        return await not_asked(self.worker) if self.cancels else []

    async def _silent(self) -> list[Cancellable]:
        return await silent_labels(self.worker) if self.cancels else []

    async def _cancel(self, order: Cancellable, actor: Actor, after: After) -> None:
        async with await connect(TEST_URL) as conn:
            await ask(conn, order.id, actor, self.now, self.rng)
        if await follow(self.worker, self.http, after, self.now, self.rng):
            self.met.add(CRASHED)

    async def _cut(self, faults: tuple[InvoiceFault, ...]) -> list[Uploaded]:
        made = await cut_bills(self.control, self.base, faults)
        self.bills.extend(made)
        return made

    async def _upload(self, bills: list[Uploaded]) -> None:
        assert self.account_id is not None  # made by the deep start
        if await upload_bills(self.control, self.account_id, bills) != "stored":
            self.met.add("a file uploaded twice")
        self.uploaded.extend(bills)

    async def _steps_due(self) -> list[Candidate]:
        found: list[Candidate] = []
        for candidate in await find_candidates(self.worker, self.now, 50):
            if candidate.consumer in STEPS:
                assert isinstance(consumer_kind(candidate.consumer), Local)
                found.append(candidate)
        return found

    async def _steps_handled(self) -> list[StoredDelivery]:
        found: list[StoredDelivery] = []
        for delivery in await handled_locally(self.worker):
            if ConsumerName(delivery.consumer) in STEPS:
                found.append(delivery)
        return found

    async def _charges(self) -> list[Case]:
        """The differences a merchant bears, or can be made to at once."""
        found: list[Case] = []
        for case in await cases(self.worker):
            if case.difference_minor >= 1_000 and case.others_minor >= 0:
                found.append(case)
        return found

    async def _decide(self, case: Case, bearer: VarianceBearer, twice: bool) -> str:
        note = await decide_on(self.control, case, bearer)
        expected = _expected(case, bearer)
        if expected is not None:
            assert note.startswith("decided") == expected, (case, bearer, note)
        if twice and note.startswith("decided"):
            again = await decide_on(self.control, case, bearer)
            assert "decided meanwhile" in again, (case, bearer, again)
            self.met.add("a form sent twice")
        return note

    async def _drain_and_check(self) -> None:
        for _ in range(10):
            self.now += timedelta(minutes=5)
            await self._catch_up()
        reached = await invoices_reached(self.worker)
        reach.record(TALLY, (reached | self.met) & set(MILESTONES))
        await check_every_action(self.worker)
        await check_drained(self.worker)
        await check_carrier_invoices(self.worker)
        await check_invoices_drained(self.worker, self.uploaded)
        await check_cancelled_drained(self.worker)
        # A person takes the rest, and every line is explained.
        for line in await open_lines(self.worker):
            assert await take_as_ours(self.control, line) == "taken as ours", line
        assert await open_lines(self.worker) == []
        await check_carrier_invoices(self.worker)
        suspense = await one_value(
            self.worker,
            "SELECT coalesce(sum(abs(b.amount)), 0)::bigint FROM ("
            "  SELECT sum(amount_minor) AS amount FROM journal_line"
            "  WHERE account_kind = 'carrier_suspense'"
            "  GROUP BY account_scope, currency) b",
            {},
            int,
        )
        assert suspense == 0
        await check_moments(self.worker, T0, self.now)
        if replay.tracing():
            replay.write_table_digests(await table_digests_async(self.worker))


def test_every_bill_is_booked_once_and_each_difference_borne_by_one(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    machine_settings = settings(deadline=None)

    def one_round(each: rounds.Round) -> None:
        replay.run_machine(CarrierInvoiceFlow, machine_settings, each=each)

    rounds.run(
        "carrier-invoice-flow",
        MILESTONES,
        TALLY,
        one_round,
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )
