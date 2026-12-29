"""The staff Payouts pages (docs/design-payouts.md §1, §2): what we owe each merchant,
how much of it may be paid now, per order why it is held, and what became of each
monthly run.

    GET  /staff/payouts                 the payouts that wait for a person, are late or
                                        did not arrive, and every merchant
    GET  /staff/payouts/{merchant_id}   one merchant's balance, runs and orders

They only read; the forms are `mor.web.staff_payout_settings`, and a payout has its own
page, `mor.web.staff_payout`. Mounted outside prod only
until staff sign-in exists, as the other staff pages.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from conventions_core.dates import nato_date, nato_minute
from html_builder import (
    Child,
    Html,
    a,
    div,
    h1,
    h2,
    p,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
)
from postgresql_kit.connection import Connect
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from mor.db.connect import connect
from mor.merchants.records import Merchant
from mor.merchants.store import find_merchant, merchants
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.balance import (
    CurrencyBalance,
    MerchantBalance,
    OrderOwed,
    merchant_balance,
)
from mor.payouts.records import (
    Destination,
    Hold,
    PayoutState,
    PayoutTerms,
    RunState,
)
from mor.payouts.release import Held, HoldReason, Releasable
from mor.payouts.review import (
    LATE_AFTER_LOCAL,
    LATE_AFTER_SWIFT,
    InTransit,
    LatePayout,
    NotArrived,
    PayoutWaiting,
    RunSeen,
    UnmatchedEvent,
    in_transit,
    late_payouts,
    not_arrived,
    payouts_waiting,
    recent_runs,
    unexplained,
    unmatched_events,
)
from mor.payouts.run import holds_left
from mor.payouts.settings import (
    destination_in_force,
    payout_currencies,
    payout_terms,
)
from mor.public_ids import (
    merchant_public_id,
    order_public_id,
    parse_merchant_id,
    shipment_public_id,
)
from mor.web.staff_layout import money_text, staff_page
from mor.web.staff_payout import (
    payout_address,
    state_text,
    transfer_text,
    wait_text,
)
from mor.web.staff_payout_settings import render_settings


PAGE = "/staff/payouts"
ORDERS_SHOWN = 200
RUNS_SHOWN = 24
EVENTS_SHOWN = 50


@dataclass(frozen=True)
class MerchantRow:
    merchant: Merchant
    balance: MerchantBalance


def reason_text(reason: HoldReason) -> str:
    match reason:
        case "not_sent":
            return "the carrier does not have the parcel yet"
        case "on_its_way":
            return "the parcel is on its way"
        case "return_window_open":
            return "the buyer can still return it"
        case "delivery_still_checked":
            return "the carrier is still asked whether the delivery stands"
        case "cancelled_not_refunded":
            return "cancelled, and the buyer is not refunded"
        case "undelivered_not_refunded":
            return "it never arrived, and the buyer is not refunded"
        case "return_open":
            return "a return is open"
        case "dispute_open":
            return "a dispute is open"
        case "loss_undecided":
            return "a dispute was lost, and nobody decided who bears it"
        case "not_settled":
            return "the PSP has not settled the payment"
        case "not_in_bank":
            return "the PSP's payout has not reached our bank"


def _money(amount_minor: int, currency: Currency) -> str:
    return money_text(Money(amount_minor, currency))


def _amounts(balance: CurrencyBalance) -> list[Child]:
    return [
        td({"class": "num"}, _money(balance.owed_minor, balance.currency)),
        td({"class": "num"}, _money(balance.held_minor, balance.currency)),
        td({"class": "num"}, _money(balance.payable_minor, balance.currency)),
    ]


def _table(headings: Sequence[str], rows: Sequence[Child]) -> Html:
    cells: list[Child] = []
    for heading in headings:
        cells.append(th({}, heading))
    return div(
        {"class": "scroll"},
        table({"class": "grid"}, thead({}, tr({}, cells)), tbody({}, rows)),
    )


def _needs(payout: PayoutWaiting) -> str:
    if payout.state == PayoutState.AWAITING_APPROVAL:
        return "to be approved"
    if payout.state != PayoutState.FUNDING:
        return "nobody knows whether a transfer was sent"
    if payout.waits_for is None:
        return "nobody knows whether a conversion was made"
    return wait_text(payout.waits_for)


def _waiting(payouts: Sequence[PayoutWaiting]) -> Child:
    if not payouts:
        return p({"class": "muted"}, "No payout waits for you.")
    rows: list[Child] = []
    for payout in payouts:
        what = _needs(payout)
        rows.append(
            tr(
                {},
                td({}, a({"href": payout_address(payout.id)}, payout.merchant_name)),
                td({}, nato_date(payout.month)),
                td({"class": "num"}, _money(payout.amount_minor, payout.currency)),
                td({}, what),
                td({}, nato_minute(payout.created_at)),
            )
        )
    return _table(("Merchant", "Month from", "Amount", "What it needs", "Made"), rows)


def _late(payouts: Sequence[LatePayout], now: datetime) -> list[Child]:
    if not payouts:
        return []
    rows: list[Child] = []
    for payout in payouts:
        days = (now - payout.approved_at).days
        rows.append(
            tr(
                {},
                td({}, a({"href": payout_address(payout.id)}, payout.merchant_name)),
                td({}, nato_date(payout.month)),
                td({"class": "num"}, _money(payout.amount_minor, payout.currency)),
                td({}, state_text(payout.state)),
                td({}, f"{nato_minute(payout.approved_at)}, {days} days ago"),
            )
        )
    return [
        h2({}, "Late"),
        p(
            {"class": "muted"},
            f"Approved more than {LATE_AFTER_LOCAL.days} days ago, or"
            f" {LATE_AFTER_SWIFT.days} by SWIFT, and still not paid. On its page you"
            " can have the rail asked again.",
        ),
        _table(("Merchant", "Month from", "Amount", "State", "Approved"), rows),
    ]


def _not_arrived(transfers: Sequence[NotArrived]) -> list[Child]:
    if not transfers:
        return []
    rows: list[Child] = []
    for each in transfers:
        rows.append(
            tr(
                {},
                td({}, a({"href": payout_address(each.payout_id)}, each.merchant_name)),
                td({}, nato_date(each.month)),
                td({"class": "num"}, str(each.number)),
                td({"class": "num"}, _money(each.amount_minor, each.currency)),
                td({}, transfer_text(each.state)),
                td({}, each.detail or ""),
                td({}, nato_minute(each.ended_at)),
            )
        )
    return [
        h2({}, "Failed or sent back"),
        p(
            {"class": "muted"},
            "The money is in the merchant's balance again, and goes with its next"
            " payout. Ask the merchant whether its account is right before then."
            " Each stays here until a later run has paid the money out.",
        ),
        _table(
            ("Merchant", "Month from", "Transfer", "Amount", "What", "Why", "When"),
            rows,
        ),
    ]


def _unmatched(events: Sequence[UnmatchedEvent]) -> list[Child]:
    if not events:
        return []
    rows: list[Child] = []
    for event in events:
        rows.append(
            tr(
                {},
                td({}, event.rail_name),
                td({}, event.vendor_event_id),
                td({}, event.reference),
                td({}, nato_minute(event.recorded_at)),
            )
        )
    return [
        h2({}, "Rail events that fit no transfer of ours"),
        p(
            {"class": "muted"},
            "Money may have moved that we know nothing of: ask the rail. The newest"
            f" {EVENTS_SHOWN}.",
        ),
        _table(("Rail", "Rail's event id", "Its reference", "Received"), rows),
    ]


def _in_transit(rows: Sequence[InTransit]) -> list[Child]:
    if not rows:
        return []
    cells: list[Child] = []
    for row in rows:
        rest = unexplained(row)
        found: Child = "nothing"
        if rest != 0:
            found = strong({}, _money(rest, row.currency))
        cells.append(
            tr(
                {},
                td({}, row.whose),
                td({"class": "num"}, _money(row.in_transit_minor, row.currency)),
                td({"class": "num"}, _money(row.awaited_minor, row.currency)),
                td({"class": "num"}, found),
            )
        )
    return [
        h2({}, "In transit"),
        p(
            {"class": "muted"},
            "What we moved for payouts and our bank has not shown yet, per merchant"
            " and, for conversions, per rail; below zero is money still to leave. What"
            " the bank has still to show goes away by itself. The rest is a charge, or"
            " an entry of a transfer or conversion that the rail never told us of:"
            " look at the ",
            a({"href": "/staff/bank"}, "bank"),
            " page.",
        ),
        _table(
            (
                "Merchant or rail",
                "In transit",
                "The bank has still to show",
                "Unexplained",
            ),
            cells,
        ),
    ]


def render_merchants(
    shown: Sequence[MerchantRow],
    waiting: Sequence[PayoutWaiting],
    late: Sequence[LatePayout],
    unpaid: Sequence[NotArrived],
    transit: Sequence[InTransit],
    unmatched: Sequence[UnmatchedEvent],
    now: datetime,
) -> Html:
    rows: list[Child] = []
    for row in shown:
        for balance in row.balance.currencies:
            href = f"{PAGE}/{merchant_public_id(row.merchant.id)}"
            rows.append(
                tr(
                    {},
                    td({}, a({"href": href}, row.merchant.display_name)),
                    _amounts(balance),
                )
            )
    listing: Child = p({"class": "muted"}, "We owe no merchant anything yet.")
    if rows:
        listing = _table(("Merchant", "Owed", "Held", "Payable now"), rows)
    return staff_page(
        "Payouts",
        PAGE,
        ("table_filter.js",),
        h1({}, "Payouts"),
        p(
            {"class": "muted"},
            "What we owe each merchant, per currency it prices in. Held is the money"
            " of orders that are not safe to pay yet. A negative amount is what the"
            " merchant owes us. Payouts are made up on the 1st of the month, and each"
            " is sent once you approve it.",
        ),
        h2({}, "Waiting for you"),
        _waiting(waiting),
        _late(late, now),
        _not_arrived(unpaid),
        _in_transit(transit),
        _unmatched(unmatched),
        h2({}, "Every merchant"),
        listing,
    )


def _why(order: OrderOwed) -> Child:
    match order.release:
        case Releasable():
            return "payable"
        case Held(reasons=reasons):
            texts: list[str] = []
            for reason in reasons:
                texts.append(reason_text(reason))
            return "held: " + "; ".join(texts)


def _order_row(order: OrderOwed) -> Html:
    amounts: list[str] = []
    for amount in order.owed:
        amounts.append(money_text(amount))
    name: Child = str(order_public_id(order.order_id))
    if order.shipment_id is not None:
        href = f"/staff/shipments/{shipment_public_id(order.shipment_id)}"
        name = a({"href": href}, name)
    return tr(
        {},
        td({}, name),
        td({}, nato_minute(order.paid_at)),
        td({"class": "num"}, ", ".join(amounts)),
        td({}, _why(order)),
    )


@dataclass(frozen=True, kw_only=True)
class MerchantPaid:
    """All that a merchant's page shows."""

    seller: Merchant
    balance: MerchantBalance
    runs: tuple[RunSeen, ...]
    holds: tuple[Hold, ...]
    terms: PayoutTerms | None
    destination: Destination | None
    currencies: tuple[Currency, ...]  # we can pay in


def _became(run: RunSeen) -> str:
    match run.state:
        case RunState.WAITING_FOR_RATE:
            return "waits for an exchange rate of the last 5 days, looked for daily"
        case RunState.NOT_APPROVED:
            return "stopped: the merchant was not approved"
        case RunState.NO_TERMS:
            return "stopped: no reserve was set"
        case RunState.NOTHING_DUE:
            return "nothing was due"
        case RunState.CARRIED_OVER:
            # `merchant_payout_run_left`, a CHECK.
            assert run.left_minor is not None
            assert run.currency is not None
            left = _money(run.left_minor, run.currency)
            return f"carried over: {left} is below the minimum"
        case RunState.PAYOUT_MADE:
            # Written with the run, in one transaction.
            assert run.paid_minor is not None
            assert run.transfer_fee_minor is not None
            assert run.currency is not None
            assert run.payout_state is not None
            state = state_text(run.payout_state)
            text = f"{_money(run.paid_minor, run.currency)}: {state}"
            if run.transfer_fee_minor > 0:
                fee = _money(run.transfer_fee_minor, run.currency)
                text += f", the transfer fee of {fee} already taken off"
            return text


def _runs(runs: Sequence[RunSeen]) -> Child:
    if not runs:
        return p({"class": "muted"}, "No runs yet.")
    rows: list[Child] = []
    for run in runs:
        rows.append(
            tr(
                {},
                td({}, nato_date(run.month), " again" if run.number > 1 else None),
                td({}, _became(run))
                if run.payout_id is None
                else td({}, a({"href": payout_address(run.payout_id)}, _became(run))),
                td({"class": "num"}, str(run.orders)),
                td({}, nato_minute(run.updated_at)),
            )
        )
    return _table(("Month from", "What became of it", "Orders paid", "Looked at"), rows)


def _holds(holds: Sequence[Hold]) -> Child:
    if not holds:
        return p({"class": "muted"}, "Nothing is held in reserve.")
    rows: list[Child] = []
    for hold in holds:
        rows.append(
            tr(
                {},
                td({"class": "num"}, money_text(hold.left)),
                td({}, nato_minute(hold.ends_at)),
            )
        )
    return _table(("Held in reserve", "Given back by the first run after"), rows)


def render_merchant(shown: MerchantPaid, note: str | None) -> Html:
    seller = shown.seller
    balance = shown.balance
    totals: list[Child] = []
    for each in balance.currencies:
        totals.append(tr({}, td({}, each.currency.value), _amounts(each)))
    rows: list[Child] = []
    for order in balance.orders[:ORDERS_SHOWN]:
        rows.append(_order_row(order))
    orders: Child = p({"class": "muted"}, "No orders yet.")
    summary: Child = None
    if totals:
        summary = _table(("Currency", "Owed", "Held", "Payable now"), totals)
    if rows:
        orders = _table(("Order", "Paid", "Left for the merchant", "State"), rows)
    left_out = len(balance.orders) - len(rows)
    return staff_page(
        seller.display_name,
        PAGE,
        ("table_filter.js",),
        p({}, a({"href": PAGE}, "All merchants")),
        h1({}, f"Payouts: {seller.display_name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        summary,
        h2({}, "Monthly runs"),
        _runs(shown.runs),
        _holds(shown.holds),
        render_settings(seller.id, shown.terms, shown.destination, shown.currencies),
        h2({}, "Orders not paid out yet"),
        p({"class": "muted"}, f"{left_out} older orders are not shown.")
        if left_out > 0
        else None,
        orders,
    )


async def merchants_page(
    database_url: str, open_connection: Connect, now: datetime
) -> Response:
    shown: list[MerchantRow] = []
    async with await connect(database_url, open_connection=open_connection) as conn:
        for seller in await merchants(conn):
            balance = await merchant_balance(conn, seller.id, now)
            shown.append(MerchantRow(seller, balance))
        waiting = await payouts_waiting(conn)
        late = await late_payouts(conn, now)
        unpaid = await not_arrived(conn)
        transit = await in_transit(conn)
        unmatched = await unmatched_events(conn, EVENTS_SHOWN)
    shown_page = render_merchants(shown, waiting, late, unpaid, transit, unmatched, now)
    return HTMLResponse(shown_page.markup)


async def merchant_page(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    merchant_id = parse_merchant_id(request.path_params["merchant_id"])
    if merchant_id is None:
        return Response("no such merchant", status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        seller = await find_merchant(conn, merchant_id)
        if seller is None:
            return Response("no such merchant", status_code=404)
        shown = MerchantPaid(
            seller=seller,
            balance=await merchant_balance(conn, merchant_id, now),
            runs=tuple(await recent_runs(conn, merchant_id, RUNS_SHOWN)),
            holds=await holds_left(conn, merchant_id),
            terms=await payout_terms(conn, merchant_id),
            destination=await destination_in_force(conn, merchant_id),
            currencies=tuple(await payout_currencies(conn)),
        )
    note = request.query_params.get("note")
    return HTMLResponse(render_merchant(shown, note).markup)
