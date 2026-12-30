"""The one race in the quote flow, with real concurrent connections
(docs/design-quote.md §5, 4d-2; conventions: a small suite of real
concurrent workers checks the locks themselves).

A buyer's address step builds while the carrier's price it needs is open,
and records that it waits on it. If the price's completion committed
between that build and the step's commit, its outcome fact would find no
one waiting, and the buyer would wait for ever. `still_open` takes a share
lock on each lookup it waits on while reading its state, so the step sees
the price finish and builds again with it (the foreign key from its wait
row alone would lock the lookup only after the state was read)."""

import asyncio
import random
from datetime import UTC, datetime, timedelta

import conventions_core.tasks
from messaging_kit.postgresql import (
    finish_delivery,
    try_lock_aggregate,
    unlock_aggregate,
)
from postgresql_kit.connection import transaction

import mor.carriers.prices
from mor.audit import Actor, ActorKind
from mor.carriers.accounts import create_carrier_account
from mor.carriers.prices import PriceCall
from mor.carriers.records import CarrierProvider, Parcel, PriceExpiry
from mor.checkout.addresses import Address
from mor.checkout.flow import Waiting, submit_address
from mor.checkout.records import AfterPayment, Customs, SessionDraft, SoldLine
from mor.checkout.sessions import create_session, session_by_id
from mor.db.connect import connect
from mor.ids import (
    ActorId,
    CarrierCode,
    CheckoutSessionId,
    CountryCode,
    DialCode,
    GoodsCategory,
    HsCode,
    MerchantSku,
    ShippingPriceLookupId,
)
from mor.markets.store import load_market
from mor.merchants.classifications import classify
from mor.merchants.ship_from import set_ship_from
from mor.merchants.store import create_merchant
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import drain_once, find_candidates
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from tests.helpers import ENV, KEYS, wire
from tests.quote.fixtures import WAREHOUSE, live_market
from tests.races import until_blocked


NOW = datetime(2026, 11, 18, 9, 30, tzinfo=UTC)
ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
PARCEL = Parcel(weight_g=1000, length_mm=200, width_mm=150, height_mm=100)
SG = Address(
    name="Tan Mei Ling",
    email="mei@example.test",
    phone_dial_code=DialCode("+65"),
    phone_number="91234567",
    line1="1 Example Road",
    line2=None,
    city="Singapore",
    region=None,
    postcode="123456",
    country=CountryCode("SG"),
)


def test_a_price_finishing_while_an_address_is_quoted_is_never_missed(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body() -> None:
        wired = wire(database_url, lambda: NOW, lambda: rng)
        sessions: list[CheckoutSessionId] = []
        async with await connect(database_url) as conn, transaction(conn):
            await load_market(conn, live_market(), "test", ACTOR, NOW, rng)
            seller = await create_merchant(
                conn,
                "Test Shop Co.",
                "Test Shop",
                CountryCode("VN"),
                100,
                ACTOR,
                NOW,
                rng,
            )
            await set_ship_from(conn, seller.id, WAREHOUSE, ACTOR, NOW, rng)
            await create_carrier_account(
                conn,
                CarrierCode("carrier"),
                CarrierProvider.FAKE,
                ProviderAccountKind.FAKE,
                "http://mor/_fake/carrier/keyed/acct",
                timedelta(seconds=2),
                timedelta(hours=24),
                PriceExpiry.CARRIER_FIRST,
                NOW,
                rng,
            )
            sku = MerchantSku("LIN-01")
            hs_code = HsCode("610910")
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
                classification_id=await classify(
                    conn, seller.id, sku, hs_code, ACTOR, NOW, rng
                ),
                maker_id=None,
                variant_id=None,
            )
            for _ in range(2):
                session = await create_session(
                    conn,
                    seller.id,
                    SessionDraft(
                        lines=(line,),
                        parcel=PARCEL,
                        merchant_reference=None,
                        return_url="https://s/t",
                        cancel_url="https://s/c",
                        after_payment=AfterPayment.OUR_PAGE,
                        storefront_id=None,
                        connection_id=None,
                        country=None,
                    ),
                    ACTOR,
                    NOW,
                    rng,
                )
                sessions.append(session.id)
            # The first buyer's address opens the carrier's price.
            assert isinstance(
                await submit_address(conn, sessions[0], SG, ENV, NOW, rng), Waiting
            )

        worker = await connect(database_url)
        completer = await connect(database_url)
        buyer = await connect(database_url)
        observer = await connect(database_url)
        tasks = conventions_core.tasks.plain()
        try:
            # The worker asks the carrier and stores its answer, holding the
            # lookup's row lock: not committed yet.
            [candidate] = [
                found
                for found in await find_candidates(worker, NOW, 50)
                if found.consumer == ConsumerName.SHIPPING_PRICE_ASK
            ]
            assert await try_lock_aggregate(worker, candidate)
            lookup_id = ShippingPriceLookupId(candidate.aggregate_id)
            async with transaction(worker):
                prepared = await mor.carriers.prices.prepare_rate(
                    worker, lookup_id, NOW, rng
                )
            assert isinstance(prepared, PriceCall)
            result = await mor.carriers.prices.ask_rate(wired.http, ENV, prepared)
            async with transaction(buyer):
                async with transaction(completer):
                    await mor.carriers.prices.complete_rate(
                        completer, lookup_id, prepared, result, NOW, rng
                    )
                    await finish_delivery(completer, candidate, NOW)

                    # The second buyer's step builds while the price still
                    # reads as open, then commits only after the price's
                    # completion has been announced: the worst order for it.
                    stepping = tasks["spawn"](
                        "second buyer",
                        submit_address(buyer, sessions[1], SG, ENV, NOW, rng),
                    )
                    await until_blocked(observer, buyer, stepping)
                await unlock_aggregate(worker, candidate)
                await tasks["wait_any"]("the second buyer", [stepping])
                tasks["result"](stepping)
                for _ in range(5):
                    await drain_once(worker, wired.http, ENV, KEYS, NOW, rng)
            for _ in range(5):
                await drain_once(worker, wired.http, ENV, KEYS, NOW, rng)

            async with await connect(database_url) as conn:
                for session_id in sessions:
                    session = await session_by_id(conn, session_id)
                    assert session.state.value == "quoted", session_id
        finally:
            await observer.close()
            await buyer.close()
            await completer.close()
            await worker.close()
            await wired.http.aclose()
            await wired.control.aclose()

    asyncio.run(body())
