"""Every page of ours in the states a person meets it, for the checks that
hold on all of them (tests/web/test_accessibility.py): one shop's sessions
from the empty address form to the invoice, then the staff pages over what
they left behind. Every merchant, buyer and address here is made up."""

import random
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from urllib.parse import urlencode

import httpx2
from postgresql_kit.connection import transaction
from postgresql_kit.rows import (
    all_values,
    one_value,
)

import tests.disputes.support
import tests.flow.catalog_actions
import tests.people.support
import tests.shops.pages
import tests.shops.support
from mor.carriers.accounts import create_carrier_account
from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierProvider, CarrierTrackingMode, PriceExpiry
from mor.catalog.boxes import set_boxes
from mor.catalog.entering import lock_entry_by_hand
from mor.catalog.quantities import shown_quantity
from mor.catalog.records import HandmadeVariant
from mor.catalog.shop_prices import shop_prices_of
from mor.catalog.store import create_product, products_of
from mor.catalog.suggestions import suggest_merchant_code
from mor.checkout import addresses
from mor.checkout.flow import QUOTE_VALID_FOR
from mor.checkout.records import (
    SESSION_LIFETIME,
    AfterPayment,
    CheckoutSession,
    SessionDraft,
)
from mor.checkout.sessions import create_session
from mor.dates import utc_minute_text
from mor.db.connect import connect
from mor.dev_vendors.carrier_invoices import invoice_file
from mor.disputes.answers import StatementAdded, add_statement
from mor.hosts.records import HostUse
from mor.ids import (
    BrandColor,
    CarrierEventId,
    CarrierInvoiceId,
    HsCode,
    JournalKey,
    MerchantId,
    MerchantSku,
    ShopProductId,
)
from mor.ledger.account import DisputeBorne, MerchantPayable
from mor.ledger.entry import build_entry, credit, debit
from mor.ledger.store import record_entry
from mor.markets.store import load_market
from mor.merchants.classifications import classify
from mor.merchants.return_settings import ReturnChoices, set_return_settings
from mor.merchants.store import read_merchant
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.order_copies.records import Keeping
from mor.orders.store import order_by_session
from mor.payouts.records import PayoutCurrency, PayoutMethod, PayoutRail
from mor.payouts.review import payout_history, recent_runs
from mor.payouts.run import run_month
from mor.payouts.settings import (
    NewDestination,
    lock_payee,
    set_destination,
    set_payout_currency,
    set_payout_terms,
)
from mor.provider_accounts import ProviderAccountKind
from mor.psp.port import CaptureMode, SettlementMode, StatusMode
from mor.public_ids import (
    dispute_public_id,
    merchant_public_id,
    order_public_id,
    payout_public_id,
    product_public_id,
    refund_public_id,
    return_public_id,
    shipment_public_id,
    shop_public_id,
)
from mor.rails.accounts import create_rail_account
from mor.rails.port import RailProvider, RailStatusMode
from mor.returns.store import order_returns
from mor.shipments.corrections import (
    Outcome,
    correct,
    preview_correction,
    shown_as,
)
from mor.shipments.history import recorded_events
from mor.shipments.inbound import store_inbox
from mor.shipments.records import Reading, State
from mor.shipments.rule_run import record_run
from mor.shipments.store import lock_shipment
from mor.shops.port import ShopBrand
from mor.shops.records import CopyStock, OrderCopies
from tests.bank.support import bank_day, book_at_bank, look_again, open_bank, show_rail
from tests.carrier_invoices.support import fake_charge, fake_invoice, fake_line
from tests.catalog.support import LINEN_DRESS, MAILER, dress_size, shown_on
from tests.disputes.support import dispute, our_dispute
from tests.helpers import KEYS, VENDOR_TIMEOUT, Wired, empty_tables
from tests.hosts.support import (
    ABROAD,
    Names,
    its,
    look_until_quiet,
    looking_at,
    target_of,
)
from tests.payments.psp_calls import script
from tests.payments.support import (
    ACTOR,
    PARCEL,
    SG_ADDRESS,
    SGD_PRICE,
    SKU,
    Setup,
    Wiring,
    approve_at_the_psp,
    attempts_of,
    drain,
    drain_all_but_invoices,
    line,
    order_url,
    pay_after_a_decline,
    pay_on_page,
    quoted_session,
    release,
    with_setup,
)
from tests.payouts.support import fresh_rates
from tests.people.support import ask, give, home, post, sign_in
from tests.quote.fixtures import live_market
from tests.refunds.support import (
    end_at_the_psp,
    made_refund,
    tries_seen,
)
from tests.returns.support import depot
from tests.shipments.support import CARRIER, fat_body, fault, shipment_of_session
from tests.shops.catalog import (
    goods,
    one_listing,
    open_shop,
    put,
    set_stock,
    with_stock,
)
from tests.shops.copies import keep_copies, new_write_key
from tests.shops.pages import enter, fetch
from tests.shops.support import (
    SHOP,
    Shops,
    compare_now,
    install,
    open_app,
    register_app,
    set_brand,
    set_taxes,
    the_connection,
    uninstall,
    with_shops,
    work,
    work_after,
)
from tests.storefront.support import (
    buy,
    cart_with,
    check_out,
    live_shop,
    load_a_market,
    quote,
    sell_abroad,
    set_line,
    storefront,
    variant_of,
    visitor_at,
)


WIRING = Wiring(
    status_mode=StatusMode.PUSH_FAT,
    capture_mode=CaptureMode.SALE,
    guard=DuplicateGuard.VENDOR_CONSTRAINT,
    settlement_mode=SettlementMode.FILE,
)
CARRIER_BASE = "http://mor/_fake/carrier/keyed/acct"
SAME_SITE = {"origin": "http://mor"}
TH_ADDRESS = {
    addresses.NAME: "Somchai Example",
    addresses.EMAIL: "somchai@example.test",
    addresses.PHONE: "081 234 5678",
    addresses.LINE1: "99/1 Soi Example",
    addresses.CITY: "Khlong Toei",
    addresses.REGION: "Bangkok",
    addresses.POSTCODE: "10110",
    addresses.COUNTRY: "TH",
}
# The quote set has a Thai duty rate for chapter 61 only: a woven shirt has
# none, so its quote there is refused.
WOVEN_SHIRT = HsCode("620520")
ORDER = "country=SG&goods=500.00&currency=SGD&hs=610910&origin=VN"
BOX = "weight=1000&length=200&width=150&height=100"


@dataclass(frozen=True, kw_only=True)
class PageState:
    route: str  # as the route table writes it (src/mor/web/main.py)
    state: str
    html: str


def _state(route: str, state: str, said: str, answer: httpx2.Response) -> PageState:
    """`said`: words only this state shows, so a page in another one fails."""
    assert answer.headers["content-type"].startswith("text/html"), (route, state)
    assert said in answer.text, f"{route}: not the page in the state {state!r}"
    return PageState(route=route, state=state, html=answer.text)


async def _open(
    setup: Setup, route: str, state: str, said: str, url: str | None = None
) -> PageState:
    """`url`: none where the route is its own address."""
    url = url or route
    answer = await setup.wired.control.get(f"http://mor{url}")
    assert answer.status_code == 200, (url, answer.status_code)
    return _state(route, state, said, answer)


async def _new_session(setup: Setup, hs_code: HsCode) -> Setup:
    """The same shop with a session that has no address yet."""
    now = setup.clock[0]
    async with await connect(setup.url) as conn, transaction(conn):
        classification_id = await classify(
            conn, setup.shop.merchant_id, SKU, hs_code, ACTOR, now, setup.rng
        )
        sold = line(SGD_PRICE, classification_id)
        session = await create_session(
            conn,
            setup.shop.merchant_id,
            SessionDraft(
                lines=(replace(sold, customs=replace(sold.customs, hs_code=hs_code)),),
                parcel=PARCEL,
                merchant_reference="order-2",
                return_url="https://shop.example/thanks",
                cancel_url="https://shop.example/cart",
                after_payment=AfterPayment.OUR_PAGE,
                storefront_id=None,
                connection_id=None,
                country=None,
                framed_by=None,
            ),
            ACTOR,
            now,
            setup.rng,
        )
    return replace(setup, session_id=session.id, option="")


async def _paid_order(setup: Setup, address: Mapping[str, str] = SG_ADDRESS) -> Setup:
    """The same shop with an order of its own, paid for."""
    asking = await _new_session(setup, HsCode("610910"))
    assert (await _send_address(asking, dict(address))).status_code == 303
    await drain(asking)
    order_of = replace(asking, option="live:exp")
    await approve_at_the_psp(order_of)
    await drain(order_of)
    return order_of


async def _quoted(setup: Setup) -> Setup:
    """The same shop with another session, quoted now."""
    quoted = await quoted_session(
        setup.url, setup.shop.merchant_id, SGD_PRICE, setup.rng, setup.clock[0]
    )
    return replace(setup, session_id=quoted.session_id, option=quoted.option)


async def _send_address(setup: Setup, form: dict[str, str]) -> httpx2.Response:
    return await setup.wired.control.post(
        f"{setup.page}/address", data=form, headers=SAME_SITE
    )


CHECKOUT = "/c/{session_id}"


async def _checkout(setup: Setup, state: str, said: str) -> PageState:
    return await _open(
        setup, CHECKOUT, state, said, setup.page.removeprefix("http://mor")
    )


async def _checkout_pages(setup: Setup) -> list[PageState]:
    pages: list[PageState] = []
    fresh = await _new_session(setup, WOVEN_SHIRT)
    pages.append(await _checkout(fresh, "no address yet", "Where should we send it?"))
    empty = await _send_address(fresh, {})
    assert empty.status_code == 400
    pages.append(
        _state(CHECKOUT, "an address with errors", "Please fill this in.", empty)
    )
    assert (await _send_address(fresh, TH_ADDRESS)).status_code == 303
    pages.append(await _checkout(fresh, "refused", "You can try another address."))

    lapsing = await _quoted(setup)
    pages.append(await _checkout(lapsing, "quoted", "This price is held until"))
    setup.clock[0] += QUOTE_VALID_FOR
    pages.append(await _checkout(lapsing, "lapsed", "This price is no longer held."))

    scanning = await _quoted(setup)
    await pay_on_page(scanning, "qr")
    pages.append(await _checkout(scanning, "confirming", "Confirming your payment…"))
    await drain(scanning)
    pages.append(await _checkout(scanning, "QR code", "Scan this code"))

    paying = await _quoted(setup)
    await pay_on_page(paying)
    await drain(paying)
    pages.append(await _checkout(paying, "card form", 'id="card-fields"'))
    await release(paying, (await attempts_of(paying))[-1], "declined")
    await drain(paying)
    pages.append(await _checkout(paying, "declined", "Your payment was declined."))
    await pay_after_a_decline(paying)
    pages.append(await _checkout(paying, "paid after its end", "refunding it in full"))
    return pages


async def _order_pages(setup: Setup) -> list[PageState]:
    pages: list[PageState] = []
    await approve_at_the_psp(setup)
    await drain_all_but_invoices(setup)
    url = (await order_url(setup)).removeprefix("http://mor")
    pages.append(
        await _open(setup, "/o/{token}", "no invoice yet", "is being prepared", url)
    )
    await drain(setup)
    pages.append(await _open(setup, "/o/{token}", "invoiced", "View invoice", url))
    pages.append(
        await _open(
            setup, "/o/{token}/invoice", "issued", "Total paid", f"{url}/invoice"
        )
    )
    return pages


async def _money_pages(setup: Setup) -> list[PageState]:
    """A settlement with a line of an unknown type, paid out in a credit
    that does not name it: an exception, and an entry to link by hand."""
    pages: list[PageState] = []
    bank = await open_bank(setup)
    cut = await setup.wired.control.post(
        f"http://mor/_fake/psp/{setup.shop.account.name}/settlements",
        json={"faults": ["unknown_type"], "bank_faults": ["no_reference"]},
    )
    assert cut.status_code == 200, cut.text
    await look_again(setup)
    await book_at_bank(setup, bank)
    await look_again(setup)
    pages.append(
        await _open(setup, "/staff/settlement", "an account", "Payouts not adding up")
    )
    pages.append(
        await _open(
            setup,
            "/staff/settlement/{account_id:uuid}",
            "an open exception, after a note",
            "Resolve</button>",
            f"/staff/settlement/{setup.shop.account.id}?note=resolved",
        )
    )
    pages.append(await _open(setup, "/staff/bank", "an account", "In suspense"))
    pages.append(await _open(setup, "/staff/payouts", "a merchant", "Payable now"))
    pages.append(
        await _open(
            setup,
            "/staff/payouts/{merchant_id}",
            "an order held",
            "has not reached our bank",
            f"/staff/payouts/{merchant_public_id(setup.shop.merchant_id)}",
        )
    )
    pages.append(
        await _open(
            setup,
            "/staff/bank/{account_id:uuid}",
            "an unexplained credit, after a note",
            "Link</button>",
            f"/staff/bank/{bank.id}?note=noted",
        )
    )
    return pages


async def _shop_pages(setup: Setup) -> list[PageState]:
    return [
        await _open(
            setup,
            "/staff/classifications",
            "a SKU",
            "Classify</button>",
            "/staff/classifications?note=done",
        ),
        await _open(
            setup,
            "/staff/shipments",
            "a shipment",
            "Tracking number",
            "/staff/shipments?note=done",
        ),
        await _open(setup, "/staff/markets/sessions", "several sessions", "completed"),
        await _open(
            setup,
            "/staff/markets/sessions/{session_id}",
            "paid",
            "PSP payment",
            f"/staff/markets/sessions/cs_{setup.session_id.hex}",
        ),
        await _open(setup, "/_fake/", "a PSP and a bank account", "cut a settlement"),
    ]


async def _shipment_dated_ahead(setup: Setup) -> PageState:
    """The paid order's shipment, booked again now that its carrier has an
    account, with an event the carrier dates hours ahead."""
    shipment = await shipment_of_session(setup)
    booked = await setup.wired.control.post(
        f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}/book",
        headers=SAME_SITE,
    )
    assert booked.status_code == 303, booked.text
    await drain(setup)
    tracking_number = (await shipment_of_session(setup)).tracking_number
    assert tracking_number is not None
    released = await setup.wired.control.post(
        f"{CARRIER_BASE}/events/release",
        json={"tracking_number": tracking_number, "dated_ahead": True},
    )
    assert released.status_code == 200, released.text
    setup.clock[0] += timedelta(hours=1)  # past the next poll
    await drain(setup)
    return await _open(
        setup,
        "/staff/shipments",
        "events dated in the future",
        "Some events are dated in the future",
    )


async def _order_of_the_parcel(setup: Setup) -> PageState:
    """The buyer's page once the carrier has the parcel."""
    async with await connect(setup.url) as conn:
        order = await order_by_session(conn, setup.session_id)
    assert order is not None
    return await _open(
        setup,
        "/o/{token}",
        "a parcel picked up",
        "Picked up by the carrier",
        f"/o/{order.buyer_token}",
    )


async def _one_shipment(setup: Setup) -> list[PageState]:
    """Its events, and one of them being corrected, before and after."""
    shipment = await shipment_of_session(setup)
    address = f"/staff/shipments/{shipment_public_id(shipment.id)}"
    route = "/staff/shipments/{shipment_id}"
    state = {
        "action": "state",
        "kind": "in_transit",
        "occurred_at": utc_minute_text(setup.clock[0]),
    }
    pages = [
        await _open(setup, route, "a shipment", "See what it changes", address),
        await _open(
            setup,
            f"{route}/correct",
            "a correction to confirm",
            "Correct it</button>",
            f"{address}/correct?{urlencode(state)}",
        ),
    ]
    async with await connect(setup.url) as conn, transaction(conn):
        change = State(ShipmentEventKind.IN_TRANSIT, setup.clock[0])
        outcome = await preview_correction(
            conn, shipment, change, ACTOR, setup.clock[0]
        )
        assert isinstance(outcome, Outcome)
        await correct(
            conn,
            shipment.id,
            change,
            "the carrier called",
            shown_as(outcome),
            ACTOR,
            setup.clock[0],
            setup.rng,
        )
    pages.append(
        await _open(
            setup,
            route,
            "corrected, after a note",
            "the carrier called",
            f"{address}?note=done",
        )
    )
    async with await connect(setup.url) as conn, transaction(conn):
        event = (await recorded_events(conn, shipment.id))[0]
        await record_run(
            conn,
            await lock_shipment(conn, shipment.id),
            (
                Reading(
                    carrier_event_id=event.carrier_event_id,
                    kind=ShipmentEventKind.HELD_AT_CUSTOMS,
                    occurred_at=event.occurred_at,
                ),
            ),
            "a code we did not know",
            ACTOR,
            setup.clock[0],
            setup.rng,
        )
    pages.append(
        await _open(
            setup, route, "a rule run again", "read again by correction 2", address
        )
    )
    return pages


async def _events_of_no_shipment(setup: Setup) -> PageState:
    """An event the carrier sent for a tracking number we do not know."""
    account_id = (await shipment_of_session(setup)).carrier_account_id
    assert account_id is not None
    async with await connect(setup.url) as conn, transaction(conn):
        await store_inbox(
            conn,
            account_id,
            CarrierTrackingMode.PUSH_FAT,
            fat_body(CarrierEventId("TE-NOT-OURS"), "NOT-OURS"),
            setup.clock[0],
            setup.rng,
        )
    await drain(setup)
    return await _open(setup, "/staff/shipments", "events of no shipment", "NOT-OURS")


async def _shipment_polled_no_more(setup: Setup) -> PageState:
    """Its carrier says nothing for 45 days: a person may poll it again."""
    setup.clock[0] += timedelta(days=45)
    await drain(setup)
    return await _open(
        setup,
        "/staff/shipments",
        "a parcel without news for long",
        "Poll again</button>",
    )


async def _differences(
    setup: Setup, upload: Callable[[bytes], Awaitable[httpx2.Response]]
) -> list[PageState]:
    """A bill with a line of the parcel, one of nobody, and one in a currency the
    quote has no rate for; a difference before and after it is decided."""
    tracking_number = (await shipment_of_session(setup)).tracking_number
    assert tracking_number is not None
    heavier = fake_line(tracking_number, fake_charge("FF", 90_000_000))
    nobodys = fake_line("NOT-OURS", fake_charge("FF", 1_000_000))
    bills = (
        fake_invoice("IN-STATES", heavier, nobodys, fake_line(None)),
        fake_invoice("IN-STATES-KRW", heavier, currency=Currency.KRW),
    )
    for bill in bills:
        assert (await upload(invoice_file(bill))).status_code == 303
        await drain(setup)
    bill_route = "/staff/carrier-invoices/{invoice_id:uuid}"
    bill_ids: list[CarrierInvoiceId] = []
    async with await connect(setup.url) as conn:
        for bill in bills:
            bill_ids.append(
                CarrierInvoiceId(
                    await one_value(
                        conn,
                        "SELECT id FROM carrier_invoice"
                        " WHERE vendor_invoice_no = %(number)s",
                        {"number": bill.number},
                        uuid.UUID,
                    )
                )
            )
        found = await all_values(
            conn,
            "SELECT v.id FROM variance_case v"
            " JOIN carrier_invoice_line l ON l.id = v.line_id"
            " WHERE l.invoice_id = %(invoice)s ORDER BY v.id, l.id",
            {"invoice": bill_ids[0]},
            uuid.UUID,
        )
    route = "/staff/carrier-differences/{case_id:uuid}"
    address = f"/staff/carrier-differences/{found[0]}"
    pages = [
        await _open(
            setup,
            bill_route,
            "a line of nobody, after a note",
            "Take as ours, for good</button>",
            f"/staff/carrier-invoices/{bill_ids[0]}?note=linked",
        ),
        await _open(
            setup,
            bill_route,
            "a line that cannot be linked",
            "it cannot be linked",
            f"/staff/carrier-invoices/{bill_ids[1]}",
        ),
        await _open(
            setup,
            "/staff/carrier-differences",
            "some to decide, after a note",
            "Take them as ours</button>",
            "/staff/carrier-differences?note=done",
        ),
        await _open(setup, route, "not decided", "Nobody decided it yet", address),
    ]
    decided = await setup.wired.control.post(
        f"http://mor{address}",
        data={"number": "1", "bearer": "merchant", "cause": "merchant_weight"},
        headers=SAME_SITE,
    )
    assert "charged" in decided.headers["location"], decided.headers["location"]
    pages.append(
        await _open(
            setup,
            route,
            "decided, after a note",
            "Decide again</button>",
            f"{address}?note=decided",
        )
    )
    return pages


async def _carrier_invoices(setup: Setup) -> list[PageState]:
    """The parcel's bill, with a total that does not add up, then its number
    again with other content; and a file we cannot read."""
    route = "/staff/carrier-invoices"
    account_id = (await shipment_of_session(setup)).carrier_account_id

    async def upload(body: bytes) -> httpx2.Response:
        return await setup.wired.control.post(
            f"http://mor{route}",
            data={"account": str(account_id)},
            files={"file": ("invoice.csv", body, "text/csv")},
            headers=SAME_SITE,
        )

    for planted in ("wrong_total", "changed_content"):
        cut = await setup.wired.control.post(
            f"{CARRIER_BASE}/invoices", json={"faults": [planted]}
        )
        assert cut.status_code == 201, cut.text
        for bill in cut.json()["invoices"]:
            file = await setup.wired.control.get(
                f"{CARRIER_BASE}/invoices/{bill['number']}"
            )
            assert (await upload(file.content)).status_code == 303
            await drain(setup)
    refused = await upload(b"not a file")
    assert refused.status_code == 400
    differences = await _differences(setup, upload)
    return [
        *differences,
        await _open(
            setup,
            route,
            "invoices, one off and one in conflict, after a note",
            "off by",
            f"{route}?note=stored",
        ),
        _state(route, "a file we cannot read", "Not stored:", refused),
    ]


async def _unbilled(setup: Setup) -> list[PageState]:
    """Nothing long delivered, then a parcel delivered and not billed yet."""
    route = "/staff/carrier-unbilled"
    pages = [await _open(setup, route, "none", "None.")]
    await approve_at_the_psp(setup)
    await drain(setup)
    shipment = await shipment_of_session(setup)
    assert shipment.tracking_number is not None
    released = await setup.wired.control.post(
        f"{CARRIER_BASE}/events/release",
        json={"tracking_number": shipment.tracking_number, "all": True},
    )
    assert released.status_code == 200, released.text
    setup.clock[0] += timedelta(hours=1)  # past the next poll
    await drain(setup)
    pages.append(
        await _open(
            setup, route, "a parcel", "shp_", f"{route}?{urlencode({'days': 0})}"
        )
    )
    return pages


async def _quote_pages(setup: Setup) -> list[PageState]:
    route = "/staff/markets"
    pages = [
        await _open(
            setup,
            "/staff/carrier-invoices",
            "no carrier yet",
            "No carrier accounts yet.",
        ),
        await _open(setup, route, "empty", "Choose a country and enter a price"),
        await _open(
            setup,
            route,
            "fields to fix",
            "Fix the fields marked above",
            f"{route}?country=SG&goods=lots&currency=SGD&go=1",
        ),
        await _open(
            setup,
            route,
            "no parcel yet",
            "Add a parcel weight to see",
            f"{route}?{ORDER}",
        ),
        await _open(
            setup, route, "a quote", "= Buyer pays", f"{route}?{ORDER}&{BOX}&go=1"
        ),
        await _open(setup, "/staff/markets/data", "one load", "in force"),
    ]
    now = setup.clock[0]
    async with await connect(setup.url) as conn, transaction(conn):
        await load_market(conn, live_market(), "live", ACTOR, now, setup.rng)
        await create_carrier_account(
            conn,
            CARRIER,
            CarrierProvider.FAKE,
            ProviderAccountKind.FAKE,
            CARRIER_BASE,
            VENDOR_TIMEOUT,
            timedelta(hours=24),
            PriceExpiry.CARRIER_FIRST,
            now,
            setup.rng,
        )
    pages.append(
        await _open(
            setup,
            route,
            "a carrier to ask",
            "No usable carrier price for this parcel.",
            f"{route}?{ORDER}&{BOX}",
        )
    )
    # A buyer's own question to the carrier: the checkout page waits for it.
    asking = await _new_session(setup, HsCode("610910"))
    assert (await _send_address(asking, SG_ADDRESS)).status_code == 303
    pages.append(
        await _checkout(asking, "being quoted", "Working out shipping, duties")
    )
    await drain(asking)
    pages.append(
        await _open(setup, "/staff/markets/answers", "a carrier's price", 'id="prices"')
    )
    pages.extend(await _unbilled(replace(asking, option="live:exp")))
    pages.append(await _shipment_dated_ahead(setup))
    pages.append(await _order_of_the_parcel(setup))
    pages.extend(await _one_shipment(setup))
    pages.extend(await _carrier_invoices(setup))
    pages.append(await _events_of_no_shipment(setup))
    pages.append(await _shipment_polled_no_more(setup))
    pages.append(
        await _open(
            setup, "/staff/markets/data", "two loads", "changes against the load before"
        )
    )
    return pages


async def _refund_pages(setup: Setup) -> list[PageState]:
    """A unit of the paid order refunded, its money back, and then the other unit
    with its answer lost."""
    async with await connect(setup.url) as conn:
        order = await order_by_session(conn, setup.session_id)
    assert order is not None
    url = f"/o/{order.buyer_token}"
    route = "/staff/refunds/{refund_id}"
    first = await made_refund(setup, order.id, 1)
    await drain(setup)
    address = f"/staff/refunds/{refund_public_id(first.refund_id)}"
    note = "/o/{token}/credit-notes/{number}"
    pages = [
        await _open(setup, "/o/{token}", "refunded", "We refunded", url),
        await _open(
            setup,
            note,
            "issued",
            "Total credited",
            f"{url}/credit-notes/CN-{setup.clock[0].year}-000001",
        ),
        await _open(setup, route, "paid", "<th>State</th><td>succeeded</td>", address),
        await _open(setup, "/_fake/", "a refund", "send back"),
    ]
    await end_at_the_psp(setup, (await tries_seen(setup))[-1], "failed")
    await drain(setup)
    await script(setup, "refund", "fail_500")
    await made_refund(setup, order.id, 1)
    await drain(setup)
    pages.append(
        await _open(
            setup, "/o/{token}", "a refund to look into", "taking longer than", url
        )
    )
    pages.append(
        await _open(
            setup,
            route,
            "came back, after a note",
            "Try again</button>",
            f"{address}?note=done",
        )
    )
    pages.append(await _open(setup, "/staff/refunds", "some", "Who bears it"))
    return pages


async def _dispute_pages(setup: Setup) -> list[PageState]:
    """An order of its own, disputed: to answer, answered and lost, with what its
    merchant says, then decided on."""
    route = "/staff/disputes/{dispute_id}"
    pages = [await _open(setup, "/staff/disputes", "none", "No disputes yet.")]
    disputed = await _paid_order(setup)
    paid = (await attempts_of(disputed))[-1].amount.amount_minor
    theirs = await dispute(disputed, paid)
    await drain(disputed)
    dispute_id = (await our_dispute(disputed, theirs)).id
    address = f"/staff/disputes/{dispute_public_id(dispute_id)}"
    async with await connect(setup.url) as conn, transaction(conn):
        told = await add_statement(
            conn, dispute_id, "They wrote that it fits.", ACTOR, setup.clock[0]
        )
        assert isinstance(told, StatementAdded)
    pages.append(
        await _open(
            setup, route, "to answer, after a note", "for good", f"{address}?note=done"
        )
    )
    pages.append(await _open(setup, "/staff/disputes", "one to answer", "answer it"))
    pages.append(await _open(setup, "/_fake/", "a dispute", "lost: "))
    sent = await setup.wired.control.post(
        f"http://mor{address}/evidence",
        data={"number": "1", "explanation": "It was delivered.\nThey signed."},
        headers=SAME_SITE,
    )
    assert sent.status_code == 303, sent.text
    await drain(disputed)
    pages.append(await _open(setup, route, "answered", "It was answered", address))
    await tests.disputes.support.bank(disputed, theirs, "lost")
    pages.append(await _open(setup, route, "lost", "Decide</button>", address))
    decided = await setup.wired.control.post(
        f"http://mor{address}/decide",
        data={"number": "1", "bearer": "ours", "cause": "fraud"},
        headers=SAME_SITE,
    )
    assert decided.status_code == 303, decided.text
    pages.append(await _open(setup, route, "decided", "Decide again</button>", address))
    return pages


async def _cancelled_pages(setup: Setup) -> list[PageState]:
    """An order of its own, by the carrier with an account: cancelled by its buyer,
    and one asked for too late."""
    pages: list[PageState] = []
    for in_time in (True, False):
        order_of = await _paid_order(setup)
        url = (await order_url(order_of)).removeprefix("http://mor")
        shipment = await shipment_of_session(order_of)
        staff = f"/staff/shipments/{shipment_public_id(shipment.id)}"
        if in_time:
            pages.append(
                await _open(
                    setup,
                    "/o/{token}/cancel",
                    "asked",
                    "Cancel your order?",
                    f"{url}/cancel",
                )
            )
        else:
            released = await setup.wired.control.post(
                f"{CARRIER_BASE}/events/release",
                json={"tracking_number": shipment.tracking_number},
            )
            assert released.status_code == 200, released.text
        if in_time:
            await fault(setup, "undecodable", "cancel")
        sent = await setup.wired.control.post(
            f"http://mor{url}/cancel", headers=SAME_SITE
        )
        assert sent.status_code == 303, sent.text
        if in_time:
            pages.append(
                await _open(
                    setup, "/o/{token}", "being cancelled", "being cancelled.", url
                )
            )
        await drain(order_of)
        if in_time:
            pages.append(
                await _open(
                    setup,
                    "/staff/shipments/{shipment_id}",
                    "a person asks the carrier",
                    "The carrier cancelled it",
                    staff,
                )
            )
            told = await setup.wired.control.post(
                f"http://mor{staff}/cancel",
                data={"step": "cancelled"},
                headers=SAME_SITE,
            )
            assert told.status_code == 303, told.text
            await drain(order_of)
        state = "cancelled" if in_time else "too late to cancel"
        said = "Nothing more is sent" if in_time else "It was too late to cancel"
        pages.append(await _open(setup, "/o/{token}", state, said, url))
        pages.append(
            await _open(
                setup,
                "/staff/shipments/{shipment_id}",
                state,
                "The order is cancelled" if in_time else "Not cancelled: the carrier",
                staff,
            )
        )
    return pages


async def _sign_in_pages(setup: Setup) -> list[PageState]:
    """How a merchant signs in, and staff saying who may."""
    wired, route = setup.wired, "/sign-in/{code_id}"
    merchant_id = setup.shop.merchant_id
    typed = await post(wired, "/sign-in", {"email": "linh"})
    page = await ask(wired, "linh@example.com")
    refused = await post(wired, page, {"code": "1"})
    await give(wired, merchant_id, "linh@example.com")
    staff = f"/staff/merchants/{merchant_public_id(merchant_id)}"
    who = await _open(
        setup, "/staff/merchants/{merchant_id}", "a person", "End access", staff
    )
    token = await sign_in(wired, "linh@example.com")
    staff_typed = await post(wired, "/staff/sign-in", {"email": "staff"})
    staff_asked = await post(wired, "/staff/sign-in", {"email": "staff@example.com"})
    staff_code_path = staff_asked.headers["location"]
    staff_refused = await post(wired, staff_code_path, {"code": "1", "totp": "2"})
    return [
        await _open(setup, "/sign-in", "empty", "Send me a code"),
        _state("/sign-in", "refused", "not one email address", typed),
        await _open(setup, route, "empty", "Code of six digits", page),
        _state(route, "refused", "That is not the code", refused),
        await _open(setup, "/staff/sign-in", "empty", "Send me a code"),
        _state("/staff/sign-in", "refused", "not one email address", staff_typed),
        await _open(
            setup,
            "/staff/sign-in/{code_id}",
            "empty",
            "Authenticator app code",
            staff_code_path,
        ),
        _state(
            "/staff/sign-in/{code_id}",
            "refused",
            "That is not right",
            staff_refused,
        ),
        who,
        _state("/merchant", "one", "Test Shop", await home(wired, token)),
        *await _shopless_pages(wired, merchant_id, token),
    ]


SIGNED_IN = "/merchant/{place}"


async def _shopless_pages(
    wired: Wired, merchant_id: MerchantId, token: str
) -> list[PageState]:
    """A merchant's that never had a shop."""
    base = f"/merchant/{merchant_public_id(merchant_id)}"
    pages: list[PageState] = []
    for path, said in (
        ("products", "Your shop has no products yet."),
        ("orders", "No order waits for you."),
        ("defaults", "You gave no maker yet"),
        ("boxes", "You gave no boxes yet"),
        ("people", "Add a colleague"),
    ):
        shown = await tests.people.support.fetch(wired, f"{base}/{path}", token)
        pages.append(_state(f"{SIGNED_IN}/{path}", "no shop", said, shown))
    refused = await post(wired, f"{base}/people", {"email": "an"}, token)
    pages.append(
        _state(f"{SIGNED_IN}/people", "refused", "not one email address", refused)
    )
    return pages


async def _signed_in_pages(
    shops: Shops, merchant_id: MerchantId, one: str
) -> list[PageState]:
    """The pages of the shop's admin, as a person who signed in to us sees them."""
    wired = shops.wired
    await give(wired, merchant_id, "chi@example.com")
    await give(wired, merchant_id, "dung@example.com")
    token = await sign_in(wired, "chi@example.com")
    place = shop_public_id((await the_connection(shops)).id)
    base = f"/merchant/{place}"
    pages = [_state("/merchant", "a shop", SHOP, await home(wired, token))]
    for path, said in (
        ("products", "which goods are meant"),
        ("orders", "No order waits for you."),
        ("defaults", "How we read your"),
        ("boxes", "200 × 150 × 50"),
        ("quantities", "its own number: 7"),
        ("storefront", "Pause it"),
        ("share", "Announcement bar"),
        ("people", "dung@example.com"),
        (one, "809,091 VND"),
    ):
        route = "products/{product_id}" if path == one else path
        shown = await tests.people.support.fetch(wired, f"{base}/{path}", token)
        pages.append(_state(f"{SIGNED_IN}/{route}", "a shop", said, shown))
    box = {"name": "Large", "length_mm": "ten"}
    refused = await post(wired, f"{base}/boxes", box, token)
    pages.append(_state(f"{SIGNED_IN}/boxes", "refused", "Not saved", refused))
    return pages


async def _product_pages(setup: Setup) -> list[PageState]:
    """No product, then one with a suggestion that lacks a SKU, before and after it is
    classified, and one that is ready."""
    route = "/staff/products"
    pages = [await _open(setup, route, "none", "No products yet.")]
    now = setup.clock[0]
    async with await connect(setup.url) as conn, transaction(conn):
        product = await create_product(
            conn,
            setup.shop.merchant_id,
            replace(LINEN_DRESS, image_urls=("https://shop.example/1.jpg",)),
            (
                HandmadeVariant(dress_size("S"), stock=None),
                HandmadeVariant(replace(dress_size("M"), merchant_sku=None), stock=3),
            ),
            ACTOR,
            now,
            setup.rng,
        )
        await suggest_merchant_code(conn, product.id, product.variants, now, setup.rng)
        entry = await lock_entry_by_hand(conn, setup.shop.merchant_id)
        await set_boxes(conn, entry, (MAILER,), ACTOR, now, setup.rng)
    address = f"{route}/{product_public_id(product.id)}"
    one = f"{route}/{{product_id}}"
    pages.append(await _open(setup, route, "one to classify", "our HS code"))
    before = await _open(
        setup,
        one,
        "with a suggestion",
        "not classified: x",
        (f"{address}?{urlencode({'note': 'not classified: x'})}"),
    )
    pages.append(before)
    assert "not counted" in before.html, "the stock of the first size"
    sent = await setup.wired.control.post(
        f"http://mor{address}/classify",
        data={"hs_code": "6204.49", "shown": shown_on(before.html)},
        headers=SAME_SITE,
    )
    assert sent.status_code == 303, sent.text
    pages.append(await _open(setup, one, "classified", "620449 since", address))
    chosen = await setup.wired.control.post(
        f"http://mor{address}/category",
        data={"category": "apparel", "seen": "0"},
        headers=SAME_SITE,
    )
    assert chosen.status_code == 303, chosen.text
    pages.append(
        await _open(setup, one, "a category chosen", "Chosen: apparel", address)
    )
    return pages


ADMIN = "/shops/{app_id}"


async def _in_admin(shops: Shops, path: str, state: str, said: str) -> PageState:
    """One of our pages there, `path` being its product's own where it is of one."""
    route = f"{ADMIN}/{path}"
    if path.startswith("products/"):
        route = f"{ADMIN}/products/{{product_id}}"
    return _state(route, state, said, await fetch(shops, path))


async def _admin_pages(setup: Setup, shops: Shops) -> list[PageState]:
    """Our app in the admin of a shop with a SKU given twice and prices with tax, before
    and after its merchant entered what is asked."""
    shell = f"/shops/{shops.app.id}?shop={SHOP}"
    pages = [await _open(setup, ADMIN, "opening", "Opening…", shell)]
    pages.append(
        await _in_admin(shops, "products", "a SKU twice", "which goods are meant")
    )
    pages.append(await _in_admin(shops, "boxes", "none", "You gave no boxes yet"))
    pages.append(await _in_admin(shops, "defaults", "none", "You gave no maker yet"))
    async with await connect(setup.url) as conn:
        connection = await the_connection(shops)
        product = (await products_of(conn, connection.merchant_id))[0]
        prices = await shop_prices_of(conn, connection.merchant_id)
    one = f"products/{product_public_id(product.id)}"
    pages.append(
        await _in_admin(shops, one, "prices with tax", "How should we read your prices")
    )
    box = {"length_mm": "200", "width_mm": "150", "height_mm": "50"}
    for path, form in (
        (
            "prices",
            {
                "setting_number": str(prices[connection.id].setting_number),
                "reading": "tax_taken_out",
                "rate": "10",
            },
        ),
        (
            "makers",
            {
                "name": "Weaver Co.",
                "line1": "1 Loom Street",
                "city": "Hue",
                "country": "VN",
                "as_default": "yes",
            },
        ),
        ("boxes", box | {"name": "Small", "weight_g": "40", "max_goods_g": "900"}),
    ):
        await enter(shops, path, form)
    pages.append(await _in_admin(shops, "boxes", "one", "200 × 150 × 50"))
    pages.append(await _in_admin(shops, "defaults", "all given", "How we read your"))
    pages.append(await _in_admin(shops, one, "all given", "809,091 VND"))
    pages.append(await _in_admin(shops, "quantities", "none set", "You set none"))
    async with await connect(setup.url) as conn:
        variant_id = product.variants[0].id
        of_one = await shown_quantity(conn, connection.id, variant_id)
        of_each = await shown_quantity(conn, connection.id, None)
    for form in (
        {"variant": str(variant_id), "quantity": "7", "seen": of_one},
        {"quantity": "3", "seen": of_each},
    ):
        await enter(shops, "quantities", form)
    pages.append(await _in_admin(shops, "quantities", "both set", "its own number: 7"))
    pages.extend(await _storefront_settings_pages(setup, shops, connection.merchant_id))
    pages.extend(await _signed_in_pages(shops, connection.merchant_id, one))
    return pages


async def _storefront_settings_pages(
    setup: Setup, shops: Shops, merchant_id: MerchantId
) -> list[PageState]:
    """In the admin and at staff, before we approve the merchant and once it is live."""
    listed, one = "/staff/merchants", "/staff/merchants/{merchant_id}"
    address = f"{listed}/{merchant_public_id(merchant_id)}"
    waits = "once we have approved your business"
    pages = [
        await _in_admin(shops, "storefront", "not approved", waits),
        await _in_admin(shops, "share", "not live", "Your storefront is not live"),
        await _open(setup, listed, "one waits", "waits for our approval"),
        await _open(setup, one, "not approved", "Save and approve", address),
    ]
    async with await connect(setup.url) as conn:
        seller = await read_merchant(conn, merchant_id)
        where = await storefront(conn, merchant_id)
    form = {
        "legal_name": "Linen Co., Ltd.",
        "display_name": seller.display_name,
        "slug": "checkout",
        "seen_legal_name": seller.legal_name,
        "seen_display_name": seller.display_name,
        "seen_slug": where.slug,
        "decide": "approve",
    }
    url = f"http://mor{address}"
    refused = await setup.wired.control.post(url, data=form, headers=SAME_SITE)
    assert refused.status_code == 422
    said = "kept for ourselves"
    pages.append(_state(one, "an address of ours", said, refused))
    sent = await setup.wired.control.post(
        url, data=form | {"slug": "linen"}, headers=SAME_SITE
    )
    assert sent.status_code == 303, sent.text
    pages.append(await _open(setup, one, "approved", "approved.", address))
    await enter(shops, "storefront/state", {"move": "go_live"})
    pages.append(await _in_admin(shops, "storefront", "live", "Pause it"))
    pages.append(await _in_admin(shops, "share", "live", "Announcement bar"))
    return pages


STOREFRONT = "/{language}/{country}"
SMALL = MerchantSku("LIN-S")


async def _on_storefront(
    shops: Shops, visitor: httpx2.AsyncClient, path: str, state: str, said: str
) -> PageState:
    """One of its pages for a buyer in Singapore."""
    route = f"{STOREFRONT}{path}"
    if path.startswith("/products/"):
        route = f"{STOREFRONT}/products/{{product_id}}"
    return _state(route, state, said, await visitor.get(f"/en/sg{path}"))


async def storefront_pages(database_url: str, rng: random.Random) -> list[PageState]:
    """A live storefront with one product, from the country to a cart with a total and
    one that cannot be ordered; then a preview."""
    pages: list[PageState] = []

    async def body(shops: Shops) -> None:
        dress = goods("p-1", SMALL, "LIN-M")
        merchant_id = await open_shop(shops, dress)
        await load_a_market(shops)
        async with await connect(shops.url) as conn:
            where = await storefront(conn, merchant_id)
            product = (await products_of(conn, merchant_id))[0]
            variant = await variant_of(conn, SMALL)
        one = f"/products/{product_public_id(product.id)}"
        async with visitor_at(shops, where.slug) as visitor:
            hidden = await visitor.get(f"/preview/{where.preview_token}/en/sg")
            pages.append(_state(STOREFRONT, "a preview", "private preview", hidden))
            await sell_abroad(shops, merchant_id)
            await set_brand(
                shops,
                ShopBrand("https://cdn.shopify.com/logo.png", BrandColor("#1d5fd1")),
            )
            await compare_now(shops)
            branded = await visitor.get("/en/sg")
            pages.append(_state(STOREFRONT, "with a logo", "logo.png", branded))
            first = await visitor.get("/")
            pages.append(_state("/", "live", "Where should we deliver", first))
            linked = await visitor.get(one)
            pages.append(
                _state(
                    "/products/{product_id}", "live", "Where should we deliver", linked
                )
            )
            for path, said in (
                ("", "Linen shirt"),
                (one, "Put in cart"),
                ("/cart", "Your cart is empty"),
                ("/terms", "You buy from"),
                ("/returns", "You can return an order"),
                ("/contact", "About a payment"),
            ):
                pages.append(await _on_storefront(shops, visitor, path, "live", said))
            await set_line(visitor, variant, 2)
            await work(shops)
            pages.append(
                await _on_storefront(
                    shops, visitor, "/cart", "a total", "Estimated total"
                )
            )
            await set_line(visitor, variant, 9)
            pages.append(
                await _on_storefront(shops, visitor, "/cart", "too few", "Only 5 left")
            )
        started = await check_out(
            shops, await cart_with(shops, merchant_id, {SMALL: 1})
        )
        assert isinstance(started, CheckoutSession), started
        await quote(shops, started.id)
        await set_stock(shops, dress.sizes[0].platform_variant_id, 0)
        await work(shops)
        gone = await shops.wired.control.get(f"/c/cs_{started.id.hex}")
        pages.append(_state(CHECKOUT, "sold out", "Back to your cart", gone))
        await set_stock(shops, dress.sizes[0].platform_variant_id, 5)
        await work(shops)
        pages.extend(await _waiting_order_pages(shops, merchant_id))

    await with_shops(database_url, "signed", body, rng)
    return pages


async def _waiting_order_pages(
    shops: Shops, merchant_id: MerchantId
) -> list[PageState]:
    """Orders that wait for their merchant: as it and its buyer see them, one confirmed
    and one it does not have."""
    control = shops.wired.control
    order_page = "/o/{token}"
    pages = [await _in_admin(shops, "orders", "none", "No order waits for you")]
    confirmed = await buy(shops, merchant_id)
    lacking = await buy(shops, merchant_id)
    async with await connect(shops.url) as conn:
        token = await one_value(
            conn,
            "SELECT buyer_token FROM order_ WHERE id = %(order)s",
            {"order": lacking},
            str,
        )
    url = f"http://mor/o/{token}"
    pages.append(await _in_admin(shops, "orders", "two wait", "Answer before"))
    pages.append(
        _state(order_page, "waits", "is checking that it has", await control.get(url))
    )
    for order_id, answer in ((confirmed, "confirm"), (lacking, "out_of_stock")):
        path = f"orders/{order_public_id(order_id)}/answer"
        await enter(shops, path, {"answer": answer})
    await work(shops)
    pages.append(
        await _in_admin(shops, "orders", "answered", "Correct the stock in your shop")
    )
    pages.append(
        _state(order_page, "not in stock", "does not have what", await control.get(url))
    )
    one = f"/staff/merchants/{merchant_public_id(merchant_id)}"
    pages.append(
        _state(
            "/staff/merchants/{merchant_id}",
            "to follow up",
            "Not sold until it corrects",
            await control.get(f"http://mor{one}"),
        )
    )
    return pages


async def copied_order_pages(database_url: str, rng: random.Random) -> list[PageState]:
    """Orders kept in their shop too: the choice before and after it is made, a copy
    that was refused, one nobody knows of, one the shop has, and one it lacks."""
    pages: list[PageState] = []
    kind = OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.NONE)

    async def body(shops: Shops) -> None:
        shirt = goods("p-1", SMALL)
        merchant_id = await live_shop(shops, with_stock(shirt, 4))
        pages.append(await _in_admin(shops, "keeping", "ours alone", "Only here"))
        no_key = await tests.shops.pages.send(
            shops, "keeping", {"keeping": "once_taken"}
        )
        said = "give us a key of your shop"
        pages.append(_state(f"{ADMIN}/keeping", "refused", said, no_key))
        await keep_copies(shops, keeping=Keeping.ONCE_TAKEN)
        await buy(shops, merchant_id)
        await tests.shops.support.fault(shops, "orders", "fail_500")
        await buy(shops, merchant_id)
        await work_after(shops, timedelta(hours=1))
        key = await new_write_key(shops)  # which nobody gave us
        await buy(shops, merchant_id)
        await enter(shops, "keeping", {"keeping": "once_taken", "write_key": key})
        await set_stock(shops, shirt.sizes[0].platform_variant_id, 0, "held")
        await buy(shops, merchant_id)
        pages.append(
            await _in_admin(shops, "keeping", "once taken", "Leave this empty to keep")
        )
        waits = await _in_admin(
            shops, "orders", "copies of each kind", "Your shop counts too few of these"
        )
        for said in ("which refused it", "We do not know whether", "it is order"):
            assert said in waits.html, said
        pages.append(waits)
        one = f"/staff/merchants/{merchant_public_id(merchant_id)}"
        shown = await shops.wired.control.get(f"http://mor{one}")
        route = "/staff/merchants/{merchant_id}"
        pages.append(_state(route, "copies left open", "may lack", shown))
        await give(shops.wired, merchant_id, "chi@example.com")
        token = await sign_in(shops.wired, "chi@example.com")
        place = shop_public_id((await the_connection(shops)).id)
        base = f"/merchant/{place}"
        signed_in = await tests.people.support.fetch(
            shops.wired, f"{base}/keeping", token
        )
        pages.append(_state(f"{SIGNED_IN}/keeping", "a shop", "Only here", signed_in))

    await with_shops(database_url, "signed", body, rng, kind)
    return pages


async def shop_selling_pages(database_url: str, rng: random.Random) -> list[PageState]:
    """Selling in the merchant's own shop: before it is approved, without a key, as one
    is made, with one, and a form that came too late."""
    pages: list[PageState] = []

    async def body(shops: Shops) -> None:
        merchant_id = await open_shop(shops, goods("p-1", SMALL))
        pages.append(
            await _in_admin(shops, "selling", "not approved", "have to approve your")
        )
        await load_a_market(shops)
        await sell_abroad(shops, merchant_id)
        pages.append(await _in_admin(shops, "selling", "no key", "has no key yet"))
        made = await tests.shops.pages.send(shops, "selling/key", {"number": "0"})
        pages.append(_state(f"{ADMIN}/selling", "a new key", "Your new key", made))
        pages.append(await _in_admin(shops, "selling", "a key", "Stop selling in my"))
        late = await tests.shops.pages.send(shops, "selling/key", {"number": "0"})
        pages.append(_state(f"{ADMIN}/selling", "too late", "Nothing changed", late))
        await give(shops.wired, merchant_id, "chi@example.com")
        token = await sign_in(shops.wired, "chi@example.com")
        place = shop_public_id((await the_connection(shops)).id)
        signed_in = await tests.people.support.fetch(
            shops.wired, f"/merchant/{place}/selling", token
        )
        pages.append(_state(f"{SIGNED_IN}/selling", "a shop", "Stop", signed_in))

    await with_shops(database_url, "signed", body, rng)
    return pages


async def own_address_pages(database_url: str, rng: random.Random) -> list[PageState]:
    """A merchant's own addresses: none, one refused, each way one can stand, and what
    staff and a merchant without a shop see."""
    pages: list[PageState] = []

    async def body(shops: Shops) -> None:
        merchant_id = await live_shop(shops, goods("p-1", SMALL))
        names = Names(gives_certificates=False)
        look = looking_at(shops.url, names, shops.wired)
        shown = {"used_for": "storefront", "host": ABROAD}

        async def as_it_stands(state: str, said: str) -> None:
            now = shops.clock[0]
            await look_until_quiet(shops.url, shops.wired, look, now, shops.rng)
            pages.append(await _in_admin(shops, "address", state, said))

        pages.append(await _in_admin(shops, "address", "none", "A name of a domain"))
        typed = shown | {"host": "fruit.example"}
        bare = await tests.shops.pages.send(shops, "address", typed)
        pages.append(_state(f"{ADMIN}/address", "refused", "the domain itself", bare))
        await enter(shops, "address", shown)
        pages.append(await _in_admin(shops, "address", "asked", "not looked for it"))
        await as_it_stands("no record", "we do not find the record")
        names.records[ABROAD] = "shops.elsewhere.example"
        await enter(shops, "address/look", shown)
        await as_it_stands("elsewhere", "its record leads to shops.elsewhere")
        async with await connect(shops.url) as conn:
            host = await its(conn, merchant_id, HostUse.STOREFRONT)
        names.records[ABROAD] = target_of(shops.url, host)
        await enter(shops, "address/look", shown)
        await as_it_stands("not open", "Your record is right")
        names.gives_certificates = True
        await enter(shops, "address/look", shown)
        await as_it_stands("in use", "In use: new buyers")
        one = f"http://mor/staff/merchants/{merchant_public_id(merchant_id)}"
        route = "/staff/merchants/{merchant_id}"
        staffs = await shops.wired.control.get(one)
        pages.append(_state(route, "its own address", "is in use", staffs))
        await give(shops.wired, merchant_id, "chi@example.com")
        token = await sign_in(shops.wired, "chi@example.com")
        place = shop_public_id((await the_connection(shops)).id)
        signed_in = await tests.people.support.fetch(
            shops.wired, f"/merchant/{place}/address", token
        )
        pages.append(_state(f"{SIGNED_IN}/address", "a shop", "In use", signed_in))

    await with_shops(database_url, "signed", body, rng)
    return pages


async def _synced_shop_pages(setup: Setup) -> list[PageState]:
    """A merchant's shop before it is compared with ours, then with a SKU given twice,
    and gone."""
    route = "/staff/products"
    shops = await register_app(setup.url, "signed", setup.wired, setup.clock, setup.rng)
    await install(shops)
    for product in ("p-1", "p-2"):
        await put(shops, goods(product, "LIN-S"))
    assert (await open_app(shops)).status_code == 200
    pages = [await _open(setup, route, "a shop connected", "Not compared yet")]
    await work(shops)
    pages.append(await _open(setup, route, "a SKU twice", "SKUs given twice"))
    for name in ("p-3", "p-4"):
        await put(shops, one_listing(name, "TEE"))
    await work(shops)
    async with await connect(setup.url) as conn:
        tee = await tests.flow.catalog_actions.product_in(
            conn, SHOP, ShopProductId("p-3")
        )
        assert tee is not None
        shown = await tests.flow.catalog_actions.shown_now(conn, tee)
        assert shown is not None
        code = HsCode("610910")
        await tests.flow.catalog_actions.classify(
            conn, tee, code, shown, setup.clock[0], setup.rng
        )
    waits = "One good, not one HS code"
    pages.append(await _open(setup, route, "listings without one code", waits))
    await set_taxes(shops, included=True)
    await compare_now(shops)
    asks = "the merchant has not said how to read them"
    pages.append(await _open(setup, route, "prices with tax", asks))
    pages.extend(await _admin_pages(setup, shops))
    await uninstall(shops)
    await work(shops)
    pages.append(await _open(setup, route, "a shop gone", "removed our app"))
    return pages


async def _undelivered_pages(setup: Setup) -> list[PageState]:
    """An order of its own, whose parcel is lost, refunded, and turns up."""
    buyer = SG_ADDRESS | {addresses.LINE1: "FOUND 1 Example Road"}
    order_of = await _paid_order(setup, buyer)
    async with await connect(setup.url) as conn:
        order = await order_by_session(conn, order_of.session_id)
    assert order is not None
    shipment = await shipment_of_session(order_of)
    staff = f"/staff/shipments/{shipment_public_id(shipment.id)}"
    route = "/staff/shipments/{shipment_id}"

    async def told(steps: int) -> None:
        for _ in range(steps):
            released = await setup.wired.control.post(
                f"{CARRIER_BASE}/events/release",
                json={"tracking_number": shipment.tracking_number},
            )
            assert released.status_code == 200, released.text
        for _ in range(2):  # a poll reads the page, the next what came of it
            order_of.clock[0] += timedelta(hours=12)
            await drain(order_of)

    await told(3)
    pages = [
        await _open(
            setup, "/staff/shipments", "a lost parcel to refund", "Refund the buyer</a>"
        ),
        await _open(
            setup, route, "a lost parcel", "A lost parcel may still turn up", staff
        ),
        await _open(
            setup,
            "/o/{token}",
            "a lost parcel",
            "The carrier reports your parcel lost.",
            f"/o/{order.buyer_token}",
        ),
    ]
    confirmed = await setup.wired.control.post(
        f"http://mor{staff}/refund",
        data={"seen": "lost", "reason": "lost"},
        headers=SAME_SITE,
    )
    assert confirmed.status_code == 303, confirmed.text
    await drain(order_of)
    pages.append(
        await _open(
            setup,
            route,
            "a lost parcel refunded",
            "goes back to the buyer",
            confirmed.headers["location"],
        )
    )
    await told(1)
    pages.append(
        await _open(
            setup,
            route,
            "a parcel that turned up after its refund",
            "Nothing is taken back from the buyer.",
            staff,
        )
    )
    return pages


async def _return_pages(setup: Setup) -> list[PageState]:
    """An order of its own, delivered: a unit claimed about and refused, both withdrawn
    from, then its label and its close, after which a person may open it again."""
    now = setup.clock[0]
    async with await connect(setup.url) as conn, transaction(conn):
        await set_return_settings(
            conn,
            setup.shop.merchant_id,
            ReturnChoices(depot(), ()),
            ACTOR,
            now,
            setup.rng,
        )
    order_of = await _paid_order(setup)
    async with await connect(setup.url) as conn:
        order = await order_by_session(conn, order_of.session_id)
    assert order is not None
    url = f"/o/{order.buyer_token}"
    shipment = await shipment_of_session(order_of)
    released = await setup.wired.control.post(
        f"{CARRIER_BASE}/events/release",
        json={"tracking_number": shipment.tracking_number, "all": True},
    )
    assert released.status_code == 200, released.text
    for _ in range(2):  # a poll reads the page, the next what came of it
        setup.clock[0] += timedelta(hours=12)
        await drain(order_of)

    async def send(way: str, form: dict[str, str]) -> httpx2.Response:
        return await setup.wired.control.post(
            f"http://mor{url}/{way}", data=form, headers=SAME_SITE
        )

    async def newest() -> str:
        async with await connect(setup.url) as conn:
            made = (await order_returns(conn, order.id))[-1]
        return f"/staff/returns/{return_public_id(made.id)}"

    async def decide(address: str, form: dict[str, str]) -> str:
        decided = await setup.wired.control.post(
            f"http://mor{address}", data=form, headers=SAME_SITE
        )
        assert decided.status_code == 303, decided.text
        return decided.headers["location"]

    order_page = "/o/{token}"
    staff = "/staff/returns/{return_id}"
    claim = {
        "number": "1",
        "units-0": "1",
        "reason": "defective",
        "explanation": "a seam is open",
    }
    pages = [
        await _open(setup, order_page, "to withdraw from", "Withdraw from", url),
        await _open(
            setup,
            "/o/{token}/withdraw",
            "asked",
            "Confirm withdrawal",
            f"{url}/withdraw",
        ),
        await _open(setup, "/o/{token}/claim", "asked", "Tell us more", f"{url}/claim"),
        _state(
            "/o/{token}/claim",
            "refused",
            "Choose what is wrong",
            await send("claim", claim | {"reason": ""}),
        ),
    ]
    assert (await send("claim", claim)).status_code == 303
    claimed = await newest()
    pages.append(await _open(setup, order_page, "claimed", "being looked at", url))
    pages.append(await _open(setup, staff, "a claim", "Reject the claim", claimed))
    noted = await decide(claimed, {"step": "reject", "because": "it was worn"})
    pages.append(
        await _open(setup, staff, "rejected, after a note", "it was worn", noted)
    )
    pages.append(await _open(setup, order_page, "rejected", "it was worn", url))

    await drain(order_of)
    assert (await send("withdraw", {"number": "2", "units-0": "1"})).status_code == 303
    await drain(order_of)
    pages.append(
        await _open(setup, order_page, "a label to send", "with this label", url)
    )
    setup.clock[0] += timedelta(days=31)
    await drain(order_of)
    pages.append(await _open(setup, order_page, "closed", "return is closed", url))
    closed = await newest()
    pages.append(await _open(setup, staff, "closed", "Open it again", closed))
    pages.append(
        await _open(setup, "/staff/returns", "some", "with the buyer, booking")
    )
    return pages


async def _payout_pages(setup: Setup) -> list[PageState]:
    """A merchant we can pay, and a month of it run."""
    route = "/staff/payouts/{merchant_id}"
    url = f"/staff/payouts/{merchant_public_id(setup.shop.merchant_id)}"
    now = setup.clock[0]
    in_vnd = PayoutCurrency(
        PayoutMethod.LOCAL_TRANSFER,
        Money(1_300_000, Currency.VND),
        Money(10_000, Currency.VND),
    )
    account = NewDestination(
        currency=Currency.VND,
        holder="Synthetic Co",
        bank="Test Bank",
        account_number="0123456789",
    )
    async with await connect(setup.url) as conn, transaction(conn):
        await set_payout_currency(conn, in_vnd, None, ACTOR, now)
        payee = await lock_payee(conn, setup.shop.merchant_id)
        assert payee is not None
        assert await set_payout_terms(conn, payee, 1, 750, ACTOR, now, setup.rng)
        refused = await set_destination(
            conn, payee, 1, account, KEYS, ACTOR, now, setup.rng
        )
        assert refused is None
    pages = [await _open(setup, route, "set up", "account ending in 6789", url)]
    async with await connect(setup.url) as conn, transaction(conn):
        payee = await lock_payee(conn, setup.shop.merchant_id)
        assert payee is not None
        await run_month(conn, payee, now.date().replace(day=1), now, setup.rng)
    pages.append(await _open(setup, route, "a month run", "nothing was due", url))
    pages.extend(await _one_payout_pages(setup, in_vnd))
    pages.append(await _open(setup, route, "a payout", "approved, on its way", url))
    return pages


async def _one_payout_pages(setup: Setup, in_vnd: PayoutCurrency) -> list[PageState]:
    """A payout that waits, one whose answer was lost, and how it ended."""
    route = "/staff/payout/{payout_id}"
    merchant_id = setup.shop.merchant_id
    now = setup.clock[0]
    owed = Money(3_000_000, Currency.VND)
    async with await connect(setup.url) as conn, transaction(conn):
        before = await recent_runs(conn, merchant_id, 1)
        entry = build_entry(
            JournalKey("test:page-states-payout"),
            "test",
            now,
            ACTOR,
            [debit(DisputeBorne(), owed), credit(MerchantPayable(merchant_id), owed)],
            now,
            setup.rng,
            payout_run_id=before[0].id,
        )
        await record_entry(conn, entry)
        payee = await lock_payee(conn, merchant_id)
        assert payee is not None
        month = (now.date().replace(day=1) + timedelta(days=32)).replace(day=1)
        await run_month(conn, payee, month, now, setup.rng)
        run = (await recent_runs(conn, merchant_id, 1))[0]
        assert run.payout_id is not None, run
        payout_id = run.payout_id
    url = f"/staff/payout/{payout_public_id(payout_id)}"
    waits = "no rail of ours sends this currency"
    pages = [await _open(setup, route, "no rail", waits, url)]
    async with await connect(setup.url) as conn, transaction(conn):
        account = await create_rail_account(
            conn,
            "pages-rail",
            RailProvider.FAKE,
            ProviderAccountKind.FAKE,
            "http://mor/_fake/rail/pages-rail",
            VENDOR_TIMEOUT,
            RailStatusMode.POLL,
            DuplicateGuard.NONE,
            DuplicateGuard.NONE,
            "",
            now,
            setup.rng,
        )
        rail = PayoutRail(account.id, None)
        await set_payout_currency(conn, in_vnd, rail, ACTOR, now)
    control = setup.wired.control
    fake = "http://mor/_fake/rail"
    await control.post(f"{fake}/pages-rail/setup", json={"keyed": False})
    dollars = {"amount": "1000.00", "currency": "USD"}
    dong = {"amount": "3000000", "currency": "VND"}
    scripted = {"account": "pages-rail", "fault": "fail_500"}
    pages.append(await _open(setup, route, "waits", "Approve 3,000,000 VND", url))
    listed = "to be approved"
    menu = "/staff/payouts"
    pages.append(await _open(setup, menu, "one waits", listed))
    same_site = {"origin": "http://mor"}
    approved = await control.post(
        f"http://mor{url}/approve", data={"destination": "1"}, headers=same_site
    )
    assert approved.status_code == 303, approved.text
    await drain(setup)
    pages.append(await _open(setup, route, "too little money", "Look now", url))
    await control.post(f"{fake}/pages-rail/top-up", json=dollars)
    await fresh_rates(setup, setup.clock[0].date())
    assert (await control.post(f"{fake}/fault", json=scripted)).status_code == 204
    looked = await control.post(f"http://mor{url}/look-for-money", headers=same_site)
    assert looked.status_code == 303, looked.text
    await drain(setup)
    unsure = "Conversion 1 needs you"
    pages.append(await _open(setup, route, "conversion lost", unsure, url))
    async with await connect(setup.url) as conn:
        history = await payout_history(conn, payout_id)
    assert history is not None
    await control.post(f"{fake}/pages-rail/top-up", json=dong)
    assert (await control.post(f"{fake}/fault", json=scripted)).status_code == 204
    never_made = await control.post(
        f"http://mor{url}/give-up-conversion",
        data={"conversion": str(history.conversions[0].id)},
        headers=same_site,
    )
    assert never_made.status_code == 303, never_made.text
    await drain(setup)
    pages.append(await _open(setup, route, "answer lost", "Transfer 1 needs you", url))
    async with await connect(setup.url) as conn:
        history = await payout_history(conn, payout_id)
    assert history is not None
    setup.clock[0] += timedelta(days=4)
    pages.append(await _open(setup, menu, "one late", "Late</h2>"))
    given_up = await control.post(
        f"http://mor{url}/give-up",
        data={"transfer": str(history.instructions[0].id)},
        headers=same_site,
    )
    assert given_up.status_code == 303, given_up.text
    pages.append(await _open(setup, route, "failed", "never sent, a person", url))
    pages.append(await _open(setup, menu, "one failed", "sent back</h2>"))
    runs_page = "/staff/payouts/{merchant_id}"
    runs = f"/staff/payouts/{merchant_public_id(merchant_id)}"
    not_there = "what did not arrive"
    pages.append(await _open(setup, runs_page, "a failed payout", not_there, runs))
    # The rail sent it after all, and the bank shows it with a charge.
    bank = await show_rail(setup, account, Currency.VND)
    await control.post(f"{fake}/pages-rail/bank-fault", json={"fault": "charge"})
    late = await control.post(
        f"{fake}/pages-rail/transfers",
        json={
            "reference": str(history.instructions[0].id),
            "amount": str(history.instructions[0].amount_minor),
            "currency": "VND",
            "method": "local_transfer",
            "holder": "Synthetic Co",
            "bank": "Test Bank",
            "account_number": "0123456789",
        },
        headers={"Idempotency-Key": "late"},
    )
    assert late.status_code == 201, late.text
    await bank_day(setup, bank)
    pages.append(await _open(setup, route, "at the bank", "transfer 1 left", url))
    again = "Ask the rail again"
    pages.append(await _open(setup, route, "look again", again, url))
    pages.append(await _open(setup, menu, "a charge", "Unexplained"))
    at_bank = f"/staff/bank/{bank.id}"
    matched = "transfer 1 of a merchant"
    pages.append(
        await _open(
            setup, "/staff/bank/{account_id:uuid}", "a transfer", matched, at_bank
        )
    )
    return pages


async def _page_states(setup: Setup) -> list[PageState]:
    pages = [
        await _open(setup, "/staff/refunds", "none", "No refunds yet"),
        await _open(setup, "/staff/returns", "none", "No returns yet"),
        await _open(setup, "/staff/payouts", "none", "We owe no merchant"),
        await _open(
            setup,
            "/staff/payouts/{merchant_id}",
            "no orders",
            "No orders yet.",
            f"/staff/payouts/{merchant_public_id(setup.shop.merchant_id)}",
        ),
    ]
    pages.extend(await _sign_in_pages(setup))
    pages.extend(await _payout_pages(setup))
    pages.extend(await _product_pages(setup))
    pages.extend(await _synced_shop_pages(setup))
    pages.extend(await _checkout_pages(setup))
    paid = await _quoted(setup)
    pages.extend(await _order_pages(paid))
    pages.extend(await _money_pages(paid))
    pages.extend(await _shop_pages(paid))
    pages.extend(await _quote_pages(paid))
    pages.extend(await _refund_pages(paid))
    pages.extend(await _cancelled_pages(paid))
    pages.extend(await _undelivered_pages(paid))
    pages.extend(await _return_pages(paid))
    pages.extend(await _dispute_pages(paid))
    # Once the session would have ended, its link no longer leads to the order.
    paid.clock[0] += SESSION_LIFETIME
    pages.append(await _checkout(paid, "paid", "Thank you, your order is paid"))
    return pages


async def page_states(database_url: str, rng: random.Random) -> list[PageState]:
    """Collect every state from an empty test database."""
    pages: list[PageState] = []

    async def collect(setup: Setup) -> None:
        pages.extend(await _page_states(setup))

    await with_setup(database_url, WIRING, collect, rng)
    for scenes in (
        storefront_pages,
        copied_order_pages,
        own_address_pages,
        shop_selling_pages,
    ):
        await empty_tables(database_url)
        pages.extend(await scenes(database_url, rng))
    return pages
