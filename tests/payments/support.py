"""Shared setup for the payment, order and invoice tests and the payment
fuzzer: a merchant, a session quoted for a made-up Singapore buyer, and a
fake PSP account in the wiring asked for, set up at the fake as a merchant
would on its dashboard; and the steps the page tests take. Every person
and address here is made up."""

import html
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import httpx2
from messaging_kit.outcome import Failed, RunResult
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.carriers.records import Parcel
from mor.checkout import addresses
from mor.checkout.addresses import parse_address
from mor.checkout.flow import submit_address
from mor.checkout.quotes import MadeQuote, read_quote
from mor.checkout.records import AfterPayment, Customs, SessionDraft, SoldLine
from mor.checkout.sessions import create_session, session_by_id
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    CheckoutSessionId,
    CountryCode,
    GoodsCategory,
    HsCode,
    MerchantId,
    MerchantSku,
    PspPaymentId,
    ServiceCode,
    SkuClassificationId,
)
from mor.markets.records import MarketSet
from mor.markets.store import load_market
from mor.merchants.classifications import classify
from mor.merchants.records import KeyEnv, KybState
from mor.merchants.ship_from import set_ship_from
from mor.merchants.store import create_api_key, create_merchant, set_kyb_state
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import drain_once, find_candidates, run_one
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.orders.store import order_by_session
from mor.payments.attempts import Attempt, session_attempts
from mor.payments.transitions import AttemptState
from mor.provider_accounts import ProviderAccountKind
from mor.psp.accounts import add_route, create_psp_account
from mor.psp.port import (
    CaptureMode,
    PaymentMethod,
    PspAccount,
    PspProvider,
    SettlementMode,
    StatusMode,
)
from tests.helpers import ENV, KEYS, VENDOR_TIMEOUT, Wired, run_all_but, wire
from tests.quote.fixtures import WAREHOUSE, quote_market
from tests.run_clock import RUN_START


NOW = RUN_START  # these helpers set up the fuzzers' runs too
ACTOR = Actor(ActorKind.SYSTEM, ActorId("test"))
PARCEL = Parcel(weight_g=1000, length_mm=200, width_mm=150, height_mm=100)
SECRET = "whsec-test"
SG_ADDRESS = {
    addresses.NAME: "Tan Mei Ling",
    addresses.EMAIL: "mei@example.test",
    addresses.PHONE: "9123 4567",
    addresses.LINE1: "1 Example Road",
    addresses.CITY: "Singapore",
    addresses.POSTCODE: "123456",
    addresses.COUNTRY: "SG",
}


SKU = MerchantSku("LIN-01")
HS_CODE = HsCode("610910")


def line(price: Money, classification_id: SkuClassificationId) -> SoldLine:
    return SoldLine(
        name="Linen shirt",
        quantity=2,
        unit_price=price,
        category=GoodsCategory("apparel"),
        merchant_sku=SKU,
        customs=Customs(
            description="Men's linen shirt, woven",
            origin_country=CountryCode("VN"),
            weight_g=300,
            hs_code=HS_CODE,
            merchant_hs_code=None,
        ),
        classification_id=classification_id,
        maker_id=None,
        variant_id=None,
    )


@dataclass(frozen=True, kw_only=True)
class Wiring:
    status_mode: StatusMode
    capture_mode: CaptureMode
    guard: DuplicateGuard
    settlement_mode: SettlementMode = SettlementMode.FILE
    refunds: Literal["at_once", "pending"] = "at_once"
    partial_refunds: bool = True


@dataclass(frozen=True)
class Shop:
    merchant_id: MerchantId
    account: PspAccount


async def make_shop(
    url: str,
    control: httpx2.AsyncClient,
    wiring: Wiring,
    rng: random.Random,
    name: str = "acct",
    market: MarketSet | None = None,
) -> Shop:
    """The merchant, the market (`quote_market()` unless given), and one
    PSP account routed by default."""
    async with await connect(url) as conn, transaction(conn):
        await load_market(
            conn, quote_market() if market is None else market, "test", ACTOR, NOW, rng
        )
        seller = await create_merchant(
            conn, "Test Shop Co.", "Test Shop", CountryCode("VN"), 100, ACTOR, NOW, rng
        )
        await set_ship_from(conn, seller.id, WAREHOUSE, ACTOR, NOW, rng)
        await set_kyb_state(conn, seller.id, KybState.APPROVED, ACTOR, NOW, rng)
        account = await create_psp_account(
            conn,
            name,
            PspProvider.FAKE,
            ProviderAccountKind.FAKE,
            f"http://mor/_fake/psp/{name}",
            VENDOR_TIMEOUT,
            wiring.status_mode,
            wiring.capture_mode,
            wiring.guard,
            (PaymentMethod.CARD, PaymentMethod.QR),
            SECRET,
            wiring.settlement_mode,
            NOW,
            rng,
            partial_refunds=wiring.partial_refunds,
        )
        await add_route(conn, account.id, None, None, NOW, ACTOR, NOW, rng)
    pushes = wiring.status_mode != StatusMode.POLL
    response = await control.post(
        f"http://mor/_fake/psp/{name}/setup",
        json={
            "capture": wiring.capture_mode.value,
            "keyed": wiring.guard == DuplicateGuard.VENDOR_CONSTRAINT,
            "webhook_url": f"http://mor/webhooks/psp/{account.id}" if pushes else None,
            "webhook_secret": SECRET if pushes else None,
            "webhook_payload": (
                ("thin" if wiring.status_mode == StatusMode.PUSH_THIN else "full")
                if pushes
                else None
            ),
            "refunds": wiring.refunds,
            "partial_refunds": wiring.partial_refunds,
        },
    )
    assert response.status_code == 204, response.text
    return Shop(seller.id, account)


@dataclass(frozen=True)
class QuotedSession:
    session_id: CheckoutSessionId
    option: str  # an option's key


async def quoted_session(
    url: str,
    merchant_id: MerchantId,
    price: Money,
    rng: random.Random,
    now: datetime = NOW,
    after_payment: AfterPayment = AfterPayment.OUR_PAGE,
    buyer: dict[str, str] = SG_ADDRESS,
    service: ServiceCode | None = None,
    line_count: int = 1,
) -> QuotedSession:
    """A session of alike lines, quoted for a Singapore address (`buyer`'s form fields):
    its id and the key of `service`'s option, or of the cheapest."""
    async with await connect(url) as conn:
        async with transaction(conn):
            classification_id = await classify(
                conn, merchant_id, SKU, HS_CODE, ACTOR, now, rng
            )
            session = await create_session(
                conn,
                merchant_id,
                SessionDraft(
                    lines=(line(price, classification_id),) * line_count,
                    parcel=PARCEL,
                    merchant_reference="order-1",
                    return_url="https://shop.example/thanks",
                    cancel_url="https://shop.example/cart",
                    after_payment=after_payment,
                    storefront_id=None,
                    connection_id=None,
                    country=None,
                    framed_by=None,
                ),
                ACTOR,
                now,
                rng,
            )
            address = parse_address(buyer, frozenset({CountryCode("SG")}))
            assert not isinstance(address, dict), address
            await submit_address(conn, session.id, address, ENV, now, rng)
        quoted = await session_by_id(conn, session.id)
        assert quoted.quote_id is not None
        quote = await read_quote(conn, quoted.quote_id)
    assert isinstance(quote, MadeQuote), quote
    if service is None:
        return QuotedSession(session.id, quote.options[0].key)
    for option in quote.options:
        if option.service == service:
            return QuotedSession(session.id, option.key)
    raise AssertionError(f"no option for {service}: {quote.options}")


SGD_PRICE = Money(2500, Currency.SGD)


FAT_SALE_KEYED = Wiring(
    status_mode=StatusMode.PUSH_FAT,
    capture_mode=CaptureMode.SALE,
    guard=DuplicateGuard.VENDOR_CONSTRAINT,
)


@dataclass(kw_only=True)
class Setup:
    url: str
    wired: Wired
    clock: list[datetime]
    shop: Shop
    session_id: CheckoutSessionId
    option: str
    rng: random.Random

    @property
    def page(self) -> str:
        return f"http://mor/c/cs_{self.session_id.hex}"


async def with_setup(
    url: str,
    wiring: Wiring,
    body: Callable[[Setup], Awaitable[None]],
    price: Money = SGD_PRICE,
    after_payment: AfterPayment = AfterPayment.OUR_PAGE,
    buyer: dict[str, str] = SG_ADDRESS,
    line_count: int = 1,
    market: MarketSet | None = None,
) -> None:
    rng = random.Random(1)
    clock = [NOW]
    wired = wire(url, lambda: clock[0], lambda: rng)
    async with wired.http, wired.control:
        shop = await make_shop(url, wired.control, wiring, rng, market=market)
        quoted = await quoted_session(
            url,
            shop.merchant_id,
            price,
            rng,
            NOW,
            after_payment,
            buyer,
            line_count=line_count,
        )
        await body(
            Setup(
                url=url,
                wired=wired,
                clock=clock,
                rng=rng,
                shop=shop,
                session_id=quoted.session_id,
                option=quoted.option,
            )
        )


async def pay_on_page(setup: Setup, method: str = "card") -> httpx2.Response:
    return await setup.wired.control.post(
        f"{setup.page}/pay",
        data={"option": setup.option, "method": method},
        headers={"origin": "http://mor"},
    )


async def order_url(setup: Setup) -> str:
    """The buyer's page of the session's order."""
    async with await connect(setup.url) as conn:
        order = await order_by_session(conn, setup.session_id)
    assert order is not None
    return f"http://mor/o/{order.buyer_token}"


async def drain(setup: Setup, rounds: int = 20, *, may_fail: bool = False) -> None:
    """Run the worker until idle, moving the clock past any retry's wait. A
    delivery that fails is a bug of ours, and fails the test, unless it is what the
    test is about (`may_fail`)."""
    async with await connect(setup.url) as worker:
        for _ in range(rounds):
            if not await _drained(setup, worker, may_fail):
                setup.clock[0] += timedelta(minutes=2)
                if not await _drained(setup, worker, may_fail):
                    return


async def _drained(setup: Setup, worker: Connection, may_fail: bool) -> list[RunResult]:
    results = await drain_once(
        worker, setup.wired.http, ENV, KEYS, setup.clock[0], setup.rng
    )
    for result in results:
        assert may_fail or not isinstance(result, Failed), result
    return results


async def attempts_of(setup: Setup) -> list[Attempt]:
    async with await connect(setup.url) as conn:
        return await session_attempts(conn, setup.session_id)


async def session_state(setup: Setup) -> str:
    async with await connect(setup.url) as conn:
        session = await session_by_id(conn, setup.session_id)
    return session.state.value


async def release(setup: Setup, attempt: Attempt, outcome: str) -> None:
    assert attempt.provider_payment_id is not None
    response = await setup.wired.control.post(
        f"http://mor/_fake/psp/{setup.shop.account.name}/payments/"
        f"{attempt.provider_payment_id}/release",
        json={"outcome": outcome},
    )
    assert response.status_code == 200, response.text


async def want_again(conn: Connection, payment_id: PspPaymentId) -> None:
    """At the PSP, an ended payment waits for its buyer once more."""
    await conn.execute(
        "UPDATE fake_vendor.psp_fake_payment SET status = 'requires_action'"
        " WHERE id = %(id)s",
        {"id": payment_id},
    )


async def pay_after_a_decline(setup: Setup) -> None:
    """The first attempt, declined, is wanted again at the PSP and paid: what a PSP
    does that lets a buyer retry behind our back."""
    declined = (await attempts_of(setup))[0]
    assert declined.state == AttemptState.DECLINED
    assert declined.provider_payment_id is not None
    async with await connect(setup.url) as conn, transaction(conn):
        await want_again(conn, declined.provider_payment_id)
    await release(setup, declined, "paid")
    await drain(setup)


def words(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


async def approve_at_the_psp(setup: Setup) -> None:
    """The buyer pays by card on the PSP's page and comes back. Invoices
    already due are held back: the caller drains."""
    paid = await pay_on_page(setup)
    assert paid.status_code == 303, paid.text
    await drain_all_but_invoices(setup)
    attempt = (await attempts_of(setup))[-1]
    assert attempt.action is not None
    back = await setup.wired.control.post(attempt.action.url, data={"outcome": "paid"})
    assert back.status_code == 303


async def drain_all_but_invoices(setup: Setup) -> None:
    """The moments between payment and invoice, made to last."""
    await drain_all_but(setup, ConsumerName.INVOICE_ISSUE)


async def drain_all_but(setup: Setup, held_back: ConsumerName) -> None:
    """The worker, at the clock's moment, holding back one consumer."""
    async with await connect(setup.url) as worker:
        await run_all_but(
            worker, setup.wired.http, (held_back,), setup.clock[0], setup.rng
        )


async def try_once(setup: Setup, consumer: ConsumerName) -> None:
    """Its one delivery that is due."""
    async with await connect(setup.url) as worker:
        due = await find_candidates(worker, setup.clock[0], 50)
        (only,) = [each for each in due if each.consumer == consumer]
        await run_one(
            worker, setup.wired.http, ENV, KEYS, only, setup.clock[0], setup.rng
        )


async def try_then_refuse(setup: Setup, consumer: ConsumerName) -> None:
    """Its delivery is tried as the caller scripted the vendor to answer, and tried
    again by a call that never leaves."""
    await try_once(setup, consumer)
    setup.clock[0] += timedelta(minutes=2)
    setup.wired.network.refuse_next = 1
    await try_once(setup, consumer)


async def merchant_auth(setup: Setup) -> dict[str, str]:
    """The headers of the shop's merchant at our API."""
    async with await connect(setup.url) as conn, transaction(conn):
        key = await create_api_key(
            conn, setup.shop.merchant_id, KeyEnv.TEST, NOW, setup.rng
        )
    return {"authorization": f"Bearer {key.text}"}


async def stranger_auth(setup: Setup) -> dict[str, str]:
    """Of another merchant."""
    async with await connect(setup.url) as conn, transaction(conn):
        other = await create_merchant(
            conn,
            "Other Shop Co.",
            "Other Shop",
            CountryCode("TH"),
            100,
            ACTOR,
            NOW,
            setup.rng,
        )
        key = await create_api_key(conn, other.id, KeyEnv.TEST, NOW, setup.rng)
    return {"authorization": f"Bearer {key.text}"}
