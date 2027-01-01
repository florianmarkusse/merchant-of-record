"""The quote flow as a Hypothesis state machine against mor_test, the
fake carrier and the worker (docs/design-quote.md §5, 4d-2), on the
synthetic set with express priced live by its carrier.

Actions: a buyer gives an address (again, or another; also a step that
crashes before it commits); asks for the current price; run a delivery;
the worker catches up; crash after an effect's `prepare`; script a
carrier fault; refuse the next connection; move the clock, now and then
past a quote's hold, across a session's expiry on the buyer page, or past the day an
ended session's details go.

After every action: each session points at its newest address, and its
state matches that address and its quote;
a session quoting always has something that will move it on (an open
lookup it waits on, or an unhandled delivery that rebuilds it), unless its
life is over; every made quote's options are their parts summed; no
session has more addresses than allowed; no advisory lock is left held.
After draining with faults off and the clock inside the sessions' life: no
session is still quoting, and no delivery is open.
"""

import asyncio
import random
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass, replace
from datetime import timedelta

from fuzz_check import replay
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from postgresql_kit.connection import transaction
from postgresql_kit.rows import (
    all_values,
    fetch_all,
    one_value,
)

from mor.audit import Actor, ActorKind
from mor.carriers.accounts import create_carrier_account
from mor.carriers.records import CarrierProvider, Parcel, PriceExpiry
from mor.checkout.addresses import Address
from mor.checkout.details import NO_DETAILS, store_details
from mor.checkout.erasure import DETAILS_KEPT_FOR
from mor.checkout.flow import QUOTE_VALID_FOR, refresh_quote, submit_address
from mor.checkout.records import (
    MAX_ADDRESSES,
    SESSION_LIFETIME,
    AfterPayment,
    Customs,
    SessionDraft,
    SoldLine,
)
from mor.checkout.sessions import create_session, session_by_id
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    CarrierCode,
    CheckoutAddressId,
    CheckoutSessionId,
    CountryCode,
    DialCode,
    GoodsCategory,
    HsCode,
    MerchantSku,
    QuoteId,
)
from mor.markets.store import load_market
from mor.merchants.classifications import classify
from mor.merchants.ship_from import set_ship_from
from mor.merchants.store import create_merchant
from mor.messaging.delivery import (
    Candidate,
)
from mor.messaging.routing import Effect, consumer_kind
from mor.messaging.worker import find_candidates
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from mor.public_ids import session_public_id
from tests.budget import Profile, examples
from tests.flow.erasure_checks import check_details_go_when_due
from tests.flow.payment_checks import catch_up, check_no_advisory_lock_is_held
from tests.flow.run_rng import run_rngs
from tests.helpers import (
    ENV,
    TEST_URL,
    VENDOR_TIMEOUT,
    carrier_faults_off,
    carrier_faults_waiting,
    crash,
    crash_around_a_call,
    deliver,
    empty_tables,
    trace_state,
    wire,
)
from tests.quote.fixtures import WAREHOUSE, live_market
from tests.run_clock import RUN_START, check_moments


@dataclass(frozen=True, kw_only=True)
class _SessionQuote:
    state: str
    address_id: CheckoutAddressId | None
    quote_id: QuoteId | None
    quote_state: str | None
    quote_address_id: CheckoutAddressId | None


@dataclass(frozen=True, kw_only=True)
class _OptionSum:
    quote_id: QuoteId
    option_no: int
    total_minor: int
    parts_minor: int


T0 = RUN_START
ACTOR = Actor(ActorKind.SYSTEM, ActorId("fuzz"))
PARCELS = (
    Parcel(weight_g=1000, length_mm=200, width_mm=150, height_mm=100),
    Parcel(weight_g=2500, length_mm=400, width_mm=300, height_mm=200),
)
FAULTS = (
    "fail_500",
    "timeout_after_work",
    "not_served",
    "undecodable",
    "parts_mismatch",
    "other_currency",
    "already_expired",
)


def _address(country: CountryCode, n: int) -> Address:
    if country == "SG":
        return Address(
            name=f"Buyer {n}",
            email=f"b{n}@example.test",
            phone_dial_code=DialCode("+65"),
            phone_number="91234567",
            line1="1 Example Road",
            line2=None,
            city="Singapore",
            region=None,
            postcode="123456",
            country=CountryCode("SG"),
        )
    return Address(
        name=f"Buyer {n}",
        email=f"b{n}@example.test",
        phone_dial_code=DialCode("+66"),
        phone_number="812345678",
        line1="99/1 Soi Example",
        line2=None,
        city="Khlong Toei",
        region="Bangkok",
        postcode="10110",
        country=CountryCode("TH"),
    )


class QuoteFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.now = T0
        self.rng: random.Random  # drawn by the run's first action
        wired = wire(TEST_URL, lambda: self.now, lambda: self.rng)
        self.network = wired.network
        self.http = wired.http
        self.control = wired.control
        self.worker: Connection = self.run(connect(TEST_URL))
        self.sessions: list[CheckoutSessionId] = []
        self.given = 0

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.sessions:
                self.run(self._drain_and_check())
        finally:
            self.run(self.http.aclose())
            self.run(self.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    # --- actions ---------------------------------------------------------

    @initialize(rng=run_rngs(), country=strategies.sampled_from(("SG", "TH")))
    def a_first_address_is_given(
        self, rng: random.Random, country: CountryCode
    ) -> None:
        self.rng = rng
        self.sessions = self.run(self._set_up())
        self.give_an_address(0, country)

    @rule(
        session=strategies.integers(0, 1), country=strategies.sampled_from(("SG", "TH"))
    )
    def give_an_address(self, session: int, country: CountryCode) -> None:
        self.given += 1

        async def step() -> None:
            async with await connect(TEST_URL) as conn, transaction(conn):
                await submit_address(
                    conn,
                    self.sessions[session],
                    _address(country, self.given),
                    ENV,
                    self.now,
                    self.rng,
                )

        self.run(step())

    @rule(
        session=strategies.integers(0, 1), country=strategies.sampled_from(("SG", "TH"))
    )
    def an_address_step_crashes_before_it_commits(
        self, session: int, country: CountryCode
    ) -> None:
        async def step() -> None:
            crashing = await connect(TEST_URL)
            async with transaction(crashing):
                await submit_address(
                    crashing,
                    self.sessions[session],
                    _address(country, 0),
                    ENV,
                    self.now,
                    self.rng,
                )
                await crash(crashing)  # dies before COMMIT

        self.run(step())

    @rule(session=strategies.integers(0, 1))
    def the_buyer_asks_for_the_current_price(self, session: int) -> None:
        async def step() -> None:
            async with await connect(TEST_URL) as conn, transaction(conn):
                await refresh_quote(
                    conn, self.sessions[session], ENV, self.now, self.rng
                )

        self.run(step())

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        candidate = self._draw_candidate(data)
        if candidate is None:
            return
        self.run(deliver(self.worker, self.http, candidate, self.now, self.rng))

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(self._catch_up())

    @rule(data=strategies.data(), with_call=strategies.booleans())
    def crash_between_commits(
        self, data: strategies.DataObject, with_call: bool
    ) -> None:
        candidate = self._draw_candidate(data)
        if candidate is None or not isinstance(
            consumer_kind(candidate.consumer), Effect
        ):
            return

        self.run(
            crash_around_a_call(
                candidate, with_call, self.http, self.network, self.now, self.rng
            )
        )

    @precondition(lambda self: self.run(carrier_faults_waiting(self.worker)) < 2)
    @rule(fault=strategies.sampled_from(FAULTS))
    def script_a_fault(self, fault: str) -> None:
        response = self.run(
            self.control.post("http://mor/_fake/carrier/faults", json={"fault": fault})
        )
        assert response.status_code == 204

    @precondition(lambda self: self.network.refuse_next < 2)
    @rule()
    def refuse_the_next_connection(self) -> None:
        self.network.refuse_next += 1

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)

    @rule()
    def clock_passes_a_quotes_hold(self) -> None:
        self.now += QUOTE_VALID_FOR

    @precondition(lambda self: self.now < T0 + SESSION_LIFETIME)
    @rule(session=strategies.integers(0, 1))
    def the_buyer_returns_as_the_session_expires(self, session: int) -> None:
        async def step() -> None:
            session_id = self.sessions[session]
            deadline = T0 + SESSION_LIFETIME
            stored = await session_by_id(self.worker, session_id)
            assert stored.expires_at == deadline

            url = f"http://mor/c/{session_public_id(session_id)}"
            self.now = deadline - timedelta(microseconds=1)
            live = await self.control.get(url)
            assert live.status_code == 200

            # No worker delivery runs between the two requests.
            self.now = deadline
            expired = await self.control.get(url)
            assert expired.status_code == 303
            assert expired.headers["location"] == "https://shop.example/cart"

            after = await session_by_id(self.worker, session_id)
            assert after.state == stored.state

        self.run(step())

    @precondition(lambda self: self.now >= T0 + SESSION_LIFETIME)
    @rule()
    def clock_passes_the_day_details_go(self) -> None:
        self.now += DETAILS_KEPT_FOR

    @rule(session=strategies.integers(0, 1))
    def the_buyer_opens_the_page(self, session: int) -> None:
        url = f"http://mor/c/{session_public_id(self.sessions[session])}"
        page = self.run(self.control.get(url))
        over = self.now >= T0 + SESSION_LIFETIME
        assert page.status_code == (303 if over else 200), page.text

    # --- checks after every action ---------------------------------------

    @invariant()
    def details_go_when_due(self) -> None:
        self.run(check_details_go_when_due(self.worker))

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, T0, self.now))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        self.run(trace_state(self.worker))

    @invariant()
    def each_state_matches_its_address_and_quote(self) -> None:
        sessions = self.run(
            fetch_all(
                self.worker,
                "SELECT s.state::text AS state, s.address_id, s.quote_id,"
                " q.state::text AS quote_state, q.address_id AS quote_address_id"
                " FROM checkout_session s LEFT JOIN quote q ON q.id = s.quote_id"
                " ORDER BY s.id",
                {},
                _SessionQuote,
            )
        )
        for session in sessions:
            address_id = session.address_id
            match session.state:
                case "open":
                    assert address_id is None and session.quote_id is None
                case "quoting":
                    assert address_id is not None and session.quote_id is None
                case "quoted":
                    assert session.quote_address_id == address_id
                    assert session.quote_state == "made"
                case "refused":
                    assert session.quote_address_id == address_id
                    assert session.quote_state == "refused"
                case "expired":
                    pass
                case _:
                    raise AssertionError(session.state)

    @invariant()
    def a_session_points_at_its_newest_address(self) -> None:
        """A late rebuild for an address the buyer has since replaced must
        not bring the old one back. `_address` numbers the buyers' names in
        the order the addresses were given."""
        behind = self.run(
            all_values(
                self.worker,
                "SELECT s.id FROM checkout_session s"
                " WHERE NOT EXISTS (SELECT 1 FROM checkout_address e"
                "  WHERE e.session_id = s.id AND e.erased_at IS NOT NULL)"
                " AND s.address_id IS DISTINCT FROM"
                " (SELECT a.id FROM checkout_address a"
                "  WHERE a.session_id = s.id"
                "  ORDER BY substring(a.name FROM '[0-9]+')::int DESC, a.id LIMIT 1)"
                " ORDER BY s.id",
                {},
                uuid.UUID,
            )
        )
        assert behind == []

    @invariant()
    def a_session_quoting_is_always_moved_on(self) -> None:
        """A missed notification would leave a buyer waiting for ever."""
        left_waiting = self.run(
            all_values(
                self.worker,
                """
                SELECT s.id FROM checkout_session s
                WHERE s.state = 'quoting' AND s.expires_at > %(now)s
                  AND NOT EXISTS (
                    SELECT 1 FROM quote_wait w
                    LEFT JOIN shipping_price_lookup p
                      ON p.id = w.shipping_price_lookup_id
                    LEFT JOIN duty_lookup d ON d.id = w.duty_lookup_id
                    WHERE w.address_id = s.address_id
                      AND (p.state = 'requested' OR d.state = 'requested'))
                  AND NOT EXISTS (
                    SELECT 1 FROM outbox_delivery od
                    WHERE od.handled_at IS NULL
                      AND ((od.consumer = 'quote_build' AND od.aggregate_id = s.id)
                        OR (od.consumer = 'quote_wait_notify'
                            AND od.aggregate_id IN (
                              SELECT coalesce(w.duty_lookup_id,
                                              w.shipping_price_lookup_id)
                              FROM quote_wait w
                              WHERE w.address_id = s.address_id))))
                ORDER BY s.id
                """,
                {"now": self.now},
                uuid.UUID,
            )
        )
        assert left_waiting == []

    @invariant()
    def every_option_is_its_parts_summed(self) -> None:
        options = self.run(
            fetch_all(
                self.worker,
                """
                SELECT o.quote_id, o.option_no, o.total_minor,
                  (SELECT coalesce(sum(p.amount_minor), 0) FROM quote_part p
                    WHERE p.quote_id = o.quote_id
                      AND (p.option_no IS NULL OR p.option_no = o.option_no))
                    AS parts_minor
                FROM quote_option o
                ORDER BY o.quote_id, o.option_no
                """,
                {},
                _OptionSum,
            )
        )
        for option in options:
            assert option.total_minor == option.parts_minor, option

    @invariant()
    def no_session_has_more_addresses_than_allowed(self) -> None:
        over = self.run(
            all_values(
                self.worker,
                "SELECT count(*) AS addresses FROM checkout_address GROUP BY session_id"
                " HAVING count(*) > %(max_addresses)s ORDER BY session_id",
                {"max_addresses": MAX_ADDRESSES},
                int,
            )
        )
        assert over == []

    @invariant()
    def no_advisory_lock_is_left_held(self) -> None:
        self.run(check_no_advisory_lock_is_held(self.worker))

    # --- helpers ---------------------------------------------------------

    async def _set_up(self) -> list[CheckoutSessionId]:
        async with await connect(TEST_URL) as conn, transaction(conn):
            await load_market(conn, live_market(), "fuzz", ACTOR, T0, self.rng)
            seller = await create_merchant(
                conn,
                "Fuzz Shop Co.",
                "Fuzz Shop",
                CountryCode("VN"),
                100,
                ACTOR,
                T0,
                self.rng,
            )
            await set_ship_from(conn, seller.id, WAREHOUSE, ACTOR, T0, self.rng)
            await create_carrier_account(
                conn,
                CarrierCode("carrier"),
                CarrierProvider.FAKE,
                ProviderAccountKind.FAKE,
                "http://mor/_fake/carrier/keyed/acct",
                VENDOR_TIMEOUT,
                timedelta(hours=6),
                PriceExpiry.CARRIER_FIRST,
                T0,
                self.rng,
            )
            sku = MerchantSku("LIN-01")
            hs_code = HsCode("610910")
            classification_id = await classify(
                conn, seller.id, sku, hs_code, ACTOR, T0, self.rng
            )
            sessions: list[CheckoutSessionId] = []
            for parcel in PARCELS:
                line = SoldLine(
                    name="Linen shirt",
                    quantity=1,
                    unit_price=Money(2500, Currency.SGD),
                    category=GoodsCategory("apparel"),
                    merchant_sku=sku,
                    customs=Customs(
                        description="Linen shirt",
                        origin_country=CountryCode("VN"),
                        weight_g=300,
                        hs_code=hs_code,
                        merchant_hs_code=None,
                    ),
                    classification_id=classification_id,
                    maker_id=None,
                    variant_id=None,
                )
                session = await create_session(
                    conn,
                    seller.id,
                    SessionDraft(
                        lines=(line,),
                        parcel=parcel,
                        merchant_reference=None,
                        return_url="https://shop.example/thanks",
                        cancel_url="https://shop.example/cart",
                        after_payment=AfterPayment.OUR_PAGE,
                        storefront_id=None,
                        connection_id=None,
                        country=None,
                        framed_by=None,
                    ),
                    ACTOR,
                    T0,
                    self.rng,
                )
                # As a shop would send them, of a buyer who came from its form.
                typed = replace(NO_DETAILS, name="Typed Buyer")
                await store_details(conn, session.id, typed, T0)
                sessions.append(session.id)
        return sessions

    async def _catch_up(self) -> None:
        await catch_up(self.worker, self.http, self.now, self.rng)

    def _draw_candidate(self, data: strategies.DataObject) -> Candidate | None:
        candidates = self.run(find_candidates(self.worker, self.now, 50))
        if not candidates:
            return None
        return data.draw(strategies.sampled_from(candidates))

    async def _drain_and_check(self) -> None:
        # Faults off; the clock moves only by retry backoffs, so a session
        # still alive must finish quoting before its life ends.
        async with transaction(self.worker):
            await carrier_faults_off(self.worker)
        self.network.refuse_next = 0
        for _ in range(30):
            self.now += timedelta(minutes=5)
            await self._catch_up()
        quoting = await one_value(
            self.worker,
            "SELECT count(*) FROM checkout_session"
            " WHERE state = 'quoting' AND expires_at > %(now)s",
            {"now": self.now},
            int,
        )
        assert quoting == 0, "a session is still quoting after the drain"
        self.now = max(self.now, T0 + SESSION_LIFETIME * 3)
        await self._catch_up()
        self.now += DETAILS_KEPT_FOR
        await self._catch_up()
        await check_details_go_when_due(self.worker)
        open_deliveries = await one_value(
            self.worker,
            "SELECT count(*) FROM outbox_delivery WHERE handled_at IS NULL",
            {},
            int,
        )
        assert open_deliveries == 0, "a delivery is still open after the drain"
        alive = await one_value(
            self.worker,
            "SELECT count(*) FROM checkout_session WHERE state <> 'expired'",
            {},
            int,
        )
        assert alive == 0, "a session outlived its life"
        await check_moments(self.worker, T0, self.now)
        await trace_state(self.worker)


def test_quotes_survive_faults_crashes_double_submits_and_deadlines(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    replay.run_machine(
        QuoteFlow,
        settings(max_examples=examples(hypothesis_profile, 30), deadline=None),
    )
