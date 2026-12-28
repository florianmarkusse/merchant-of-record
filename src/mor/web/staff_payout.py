"""One payout's staff page (docs/design-payouts.md §6): what it pays and where, a
person's yes or no, how its money is gathered, each transfer with its whole history, and
what to do about an answer that was lost.

    GET  /staff/payout/{payout_id}
    POST /staff/payout/{payout_id}/approve      {destination}
    POST /staff/payout/{payout_id}/refuse
    POST /staff/payout/{payout_id}/look-again   {transfer}
    POST /staff/payout/{payout_id}/give-up      {transfer}
    POST /staff/payout/{payout_id}/look-for-money
    POST /staff/payout/{payout_id}/look-for-conversion  {conversion}
    POST /staff/payout/{payout_id}/give-up-conversion   {conversion}

The approval carries the number of the account shown, so money never goes to one the
approver did not see. Mounted outside prod only until staff sign-in exists, as the other
staff pages; until then the actor is this page, not a person.
"""

import random
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode

import msgspec
from conventions_core.dates import nato_date, nato_minute
from html_builder import (
    Child,
    Html,
    a,
    button,
    div,
    form,
    h1,
    h2,
    input_,
    p,
    section,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
)
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.bank.port import BankSide
from mor.db.connect import Connection, connect
from mor.ids import (
    ActorId,
    MerchantPayoutId,
    PayoutConversionId,
    PayoutInstructionId,
)
from mor.merchants.store import read_merchant
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.approving import (
    Approved,
    Blocked,
    Blocker,
    DestinationChanged,
    Done,
    NotStuck,
    NotWaiting,
    Withdrawn,
    approve,
    blocker_of,
    give_up,
    give_up_conversion,
    look_again,
    look_for_conversion,
    look_for_money,
    misfit_of,
    refuse,
)
from mor.payouts.balance import merchant_balance
from mor.payouts.records import (
    ConversionState,
    Destination,
    FundingWait,
    PayoutDecision,
    PayoutState,
    WithdrawnReason,
)
from mor.payouts.review import (
    BankShown,
    ConversionSeen,
    DecisionSeen,
    InstructionSeen,
    PayoutHistory,
    payout_history,
    read_destination,
)
from mor.payouts.settings import (
    LockedPayee,
    destination_in_force,
    lock_payee,
    payout_rail,
)
from mor.payouts.store import payout_merchant
from mor.payouts.transfers import TransferState, can_look_again
from mor.public_ids import merchant_public_id, parse_payout_id, payout_public_id
from mor.web.forms import read_form, same_origin
from mor.web.staff_layout import money_text, staff_page


PERSON = Actor(ActorKind.STAFF, ActorId("staff_page"))
MENU_PAGE = "/staff/payouts"
NO_SUCH_PAYOUT = "no such payout"


class ApproveForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    destination: Annotated[str, Meta(pattern=r"^[0-9]{1,6}$")]  # the number shown


class TransferForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    transfer: PayoutInstructionId


class ConversionForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    conversion: PayoutConversionId


def payout_address(payout_id: MerchantPayoutId) -> str:
    return f"/staff/payout/{payout_public_id(payout_id)}"


def _money(amount_minor: int, currency: Currency) -> str:
    return money_text(Money(amount_minor, currency))


# --- words ---------------------------------------------------------------------------


def state_text(state: PayoutState) -> str:
    match state:
        case PayoutState.AWAITING_APPROVAL:
            return "waits for approval"
        case PayoutState.FUNDING:
            return "approved, its money is being gathered"
        case PayoutState.INSTRUCTED:
            return "approved, on its way"
        case PayoutState.PAID:
            return "paid"
        case PayoutState.FAILED:
            return "failed: what did not arrive is in the balance again"
        case PayoutState.RETURNED:
            return "sent back: what came back is in the balance again"
        case PayoutState.WITHDRAWN:
            return "withdrawn, nothing was sent"


def wait_text(wait: FundingWait) -> str:
    match wait:
        case FundingWait.TURN:
            return "waits until another payout's conversion is known to be made or not"
        case FundingWait.RATE:
            return "waits for exchange rates less than 5 days old"
        case FundingWait.MONEY:
            return "waits for money: all that its rail account holds is too little"


def conversion_text(state: ConversionState) -> str:
    match state:
        case ConversionState.REQUESTED:
            return "not answered yet"
        case ConversionState.BOOKED:
            return "made, what it bought is on its way"
        case ConversionState.SETTLED:
            return "done"
        case ConversionState.REFUSED:
            return "refused by the rail"
        case ConversionState.NEEDS_PERSON:
            return "needs a person"
        case ConversionState.GIVEN_UP:
            return "never made, a person found"


def transfer_text(state: TransferState) -> str:
    match state:
        case TransferState.REQUESTED:
            return "not answered yet"
        case TransferState.PENDING:
            return "taken by the rail"
        case TransferState.PAID:
            return "paid"
        case TransferState.FAILED:
            return "failed"
        case TransferState.RETURNED:
            return "sent back"
        case TransferState.NEEDS_PERSON:
            return "needs a person"
        case TransferState.GIVEN_UP:
            return "never sent, a person found"


def _reason_text(reason: WithdrawnReason) -> str:
    match reason:
        case WithdrawnReason.BALANCE_CHANGED:
            return "the balance no longer covers it"
        case WithdrawnReason.CURRENCY_CHANGED:
            return "the merchant is now paid in another currency"
        case WithdrawnReason.REFUSED:
            return "a person refused it"


def _blocker_text(blocker: Blocker) -> str:
    match blocker:
        case "merchant_not_approved":
            return "the merchant is not approved"
        case "no_rail":
            return "no rail of ours sends this currency"


# --- the page ------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class PayoutPage:
    history: PayoutHistory
    destination: Destination  # in force, or the one it was approved for
    blocker: Blocker | None
    misfit: WithdrawnReason | None


def _grid(headings: tuple[str, ...], rows: list[Child]) -> Html:
    heads: list[Child] = []
    for heading in headings:
        heads.append(th({}, heading))
    return div(
        {"class": "scroll"},
        table({"class": "grid"}, thead({}, tr({}, heads)), tbody({}, rows)),
    )


def _fact(name: str, value: Child) -> Html:
    return tr({}, th({}, name), td({}, value))


def _decided(decision: DecisionSeen | None) -> str:
    if decision is None:
        return "not yet"
    when = f"{nato_minute(decision.decided_at)} by {decision.actor_id}"
    match decision.decision:
        case PayoutDecision.APPROVED:
            return f"approved {when}"
        case PayoutDecision.WITHDRAWN:
            assert decision.reason is not None, "a CHECK"
            return f"withdrawn {when}: {_reason_text(decision.reason)}"


def _facts(shown: PayoutPage) -> Html:
    facts = shown.history.facts
    to = shown.destination
    their_page = f"{MENU_PAGE}/{merchant_public_id(facts.merchant_id)}"
    month = nato_date(facts.month)
    if facts.run_number > 1:
        month += f", run {facts.run_number}"
    rows: list[Child] = [
        _fact("Merchant", a({"href": their_page}, facts.merchant_name)),
        _fact("Month from", month),
        _fact("State", state_text(facts.state)),
        _fact("We send", _money(facts.amount_minor, facts.currency)),
        _fact(
            "Transfer fee, taken off", _money(facts.transfer_fee_minor, facts.currency)
        ),
        _fact("To", f"{to.holder}, {to.bank}, account ending in {to.last_four}"),
        _fact("Orders", str(facts.orders)),
        _fact("Made", nato_minute(facts.created_at)),
        _fact("Decided", _decided(shown.history.decision)),
        _fact("Changed", nato_minute(facts.updated_at)),
    ]
    return div({"class": "scroll"}, table({"class": "grid"}, tbody({}, rows)))


def _parts(history: PayoutHistory) -> Html:
    rows: list[Child] = []
    for part in history.parts:
        rows.append(
            tr(
                {},
                td({}, part.currency.value),
                td({"class": "num"}, _money(part.payable_minor, part.currency)),
                td({"class": "num"}, _money(part.reserve_minor, part.currency)),
                td({"class": "num"}, _money(part.paid_minor, history.facts.currency)),
            )
        )
    return _grid(("Currency", "Taken off the balance", "To the reserve", "Paid"), rows)


def _decide(shown: PayoutPage) -> Html | None:
    facts = shown.history.facts
    if facts.state != PayoutState.AWAITING_APPROVAL:
        return None
    to = shown.destination
    address = payout_address(facts.id)
    amount = _money(facts.amount_minor, facts.currency)
    notes: list[Child] = []
    if to.id != facts.destination_id:
        notes.append(
            p(
                {},
                strong({}, "The account changed after this payout was made up,"),
                f" on {nato_minute(to.created_at)}. Ask the merchant, on a way you"
                " knew before, whether the new one is theirs.",
            )
        )
    if shown.misfit is not None:
        notes.append(
            p(
                {},
                f"It no longer fits: {_reason_text(shown.misfit)}. Approving withdraws"
                " it, and the month is run again with today's balance.",
            )
        )
    approving: Child
    if shown.blocker is None:
        approving = form(
            {"method": "post", "action": f"{address}/approve"},
            input_({"type": "hidden", "name": "destination", "value": str(to.number)}),
            button({"type": "submit"}, f"Approve {amount}"),
        )
    else:
        approving = p({}, f"It cannot be approved now: {_blocker_text(shown.blocker)}.")
    return section(
        {},
        h2({}, "Approve"),
        notes,
        approving,
        p({}, "Refused, the money stays in the balance for the next month."),
        form(
            {"method": "post", "action": f"{address}/refuse"},
            button({"type": "submit"}, "Refuse"),
        ),
    )


def _stuck(address: str, transfer: InstructionSeen) -> Html:
    held = input_({"type": "hidden", "name": "transfer", "value": str(transfer.id)})
    return section(
        {},
        h2({}, f"Transfer {transfer.number} needs you"),
        p(
            {},
            f"Look at {transfer.rail_name} for our reference {transfer.id}. We never"
            " send it again by ourselves, as the merchant could then be paid twice."
            " If the rail has it, let us look again. Say that it was never sent only"
            " if the rail says so: the money is then in the balance again.",
        ),
        form(
            {"method": "post", "action": f"{address}/look-again"},
            held,
            button({"type": "submit"}, f"Look again for transfer {transfer.number}"),
        ),
        form(
            {"method": "post", "action": f"{address}/give-up"},
            held,
            button({"type": "submit"}, f"Transfer {transfer.number} was never sent"),
        ),
    )


def _look_again(history: PayoutHistory) -> Html | None:
    """For those that went out. One that needs a person has its own section."""
    forms: list[Child] = []
    for each in history.instructions:
        if each.state == TransferState.NEEDS_PERSON or not can_look_again(each.state):
            continue
        forms.append(
            form(
                {
                    "method": "post",
                    "action": f"{payout_address(history.facts.id)}/look-again",
                },
                input_({"type": "hidden", "name": "transfer", "value": str(each.id)}),
                button({"type": "submit"}, f"Look again for transfer {each.number}"),
            )
        )
    if not forms:
        return None
    return section(
        {},
        h2({}, "Ask the rail again"),
        p(
            {},
            "For a transfer that takes long, or whose money came back without the rail"
            " telling us. We only ask what the rail has of it, and never send it again."
            " What it says is under What happened to them.",
        ),
        forms,
    )


def _gathering(history: PayoutHistory) -> Html | None:
    """Why it waits, and the button for once that was mended."""
    facts = history.facts
    if facts.state != PayoutState.FUNDING or facts.waits_for is None:
        return None
    return section(
        {},
        h2({}, "Its money is not there yet"),
        p(
            {},
            f"It {wait_text(facts.waits_for)}. We look again by ourselves, at least"
            " once a day.",
        ),
        form(
            {
                "method": "post",
                "action": f"{payout_address(facts.id)}/look-for-money",
            },
            button({"type": "submit"}, "Look now"),
        ),
    )


def _stuck_conversion(address: str, conversion: ConversionSeen) -> Html:
    held = input_({"type": "hidden", "name": "conversion", "value": str(conversion.id)})
    return section(
        {},
        h2({}, f"Conversion {conversion.number} needs you"),
        p(
            {},
            f"Look at {conversion.rail_name} for our reference {conversion.id}. We"
            " never ask for it again by ourselves, as we could then buy twice. If the"
            " rail has it, let us look again. Say that it was never made only if the"
            " rail says so: we then buy what is missing anew.",
        ),
        form(
            {"method": "post", "action": f"{address}/look-for-conversion"},
            held,
            button(
                {"type": "submit"}, f"Look again for conversion {conversion.number}"
            ),
        ),
        form(
            {"method": "post", "action": f"{address}/give-up-conversion"},
            held,
            button(
                {"type": "submit"}, f"Conversion {conversion.number} was never made"
            ),
        ),
    )


def _optional_money(amount_minor: int | None, currency: Currency) -> str:
    return "unknown" if amount_minor is None else _money(amount_minor, currency)


def _conversions(history: PayoutHistory) -> list[Child]:
    if not history.conversions:
        return []
    rows: list[Child] = []
    for each in history.conversions:
        verb = "buy" if each.asked_currency == each.buy_currency else "sell"
        at = each.converted_at
        rows.append(
            tr(
                {},
                td({"class": "num"}, str(each.number)),
                td({}, f"{verb} {_money(each.asked_minor, each.asked_currency)}"),
                td(
                    {"class": "num"},
                    _optional_money(each.sold_minor, each.sell_currency),
                ),
                td(
                    {"class": "num"},
                    _optional_money(each.bought_minor, each.buy_currency),
                ),
                td({}, conversion_text(each.state)),
                td({}, each.rail_name),
                td({}, each.provider_conversion_id or "unknown"),
                td({}, "unknown" if at is None else nato_minute(at)),
                td({"class": "num"}, str(each.sends)),
            )
        )
    steps: list[Child] = []
    for step in history.conversion_steps:
        steps.append(
            tr(
                {},
                td({"class": "num"}, str(step.number)),
                td({}, conversion_text(step.state)),
                td({}, step.detail or ""),
                td({}, nato_minute(step.recorded_at)),
                td({}, step.actor_id),
            )
        )
    return [
        section(
            {},
            h2({}, "Conversions"),
            _grid(
                (
                    "Conversion",
                    "Asked",
                    "Sold",
                    "Bought",
                    "State",
                    "Rail",
                    "Rail's id",
                    "Rail's date",
                    "Sent",
                ),
                rows,
            ),
        ),
        section(
            {},
            h2({}, "What happened to the conversions"),
            _grid(("Conversion", "Became", "Why", "When", "By"), steps),
        ),
    ]


def _transfers(history: PayoutHistory) -> list[Child]:
    if not history.instructions:
        return []
    rows: list[Child] = []
    for each in history.instructions:
        rows.append(
            tr(
                {},
                td({"class": "num"}, str(each.number)),
                td({"class": "num"}, _money(each.amount_minor, each.currency)),
                td({}, transfer_text(each.state)),
                td({}, each.rail_name),
                td({}, each.provider_transfer_id or "unknown"),
                td({"class": "num"}, str(each.sends)),
            )
        )
    steps: list[Child] = []
    for step in history.steps:
        steps.append(
            tr(
                {},
                td({"class": "num"}, str(step.number)),
                td({}, transfer_text(step.state)),
                td({}, step.detail or ""),
                td({}, nato_minute(step.recorded_at)),
                td({}, step.actor_id),
            )
        )
    events: list[Child] = []
    for event in history.events:
        events.append(
            tr(
                {},
                td({"class": "num"}, str(event.number)),
                td({}, event.vendor_event_id),
                td({}, event.kind.value),
                td({"class": "num"}, _money(event.amount_minor, event.currency)),
                td({}, event.failure or ""),
                td({}, nato_minute(event.occurred_at)),
                td({}, nato_minute(event.recorded_at)),
            )
        )
    said: Child = p({"class": "muted"}, "No event yet.")
    if events:
        said = _grid(
            (
                "Transfer",
                "Rail's event id",
                "What",
                "Amount",
                "Why",
                "Rail's date",
                "Received",
            ),
            events,
        )
    return [
        section(
            {},
            h2({}, "Transfers"),
            _grid(("Transfer", "Amount", "State", "Rail", "Rail's id", "Sent"), rows),
        ),
        section(
            {},
            h2({}, "What happened to them"),
            _grid(("Transfer", "Became", "Why", "When", "By"), steps),
        ),
        section({}, h2({}, "What the rail said"), said),
    ]


def _shown_text(entry: BankShown) -> str:
    if entry.transfer is not None:
        match entry.side:
            case BankSide.OUT:
                return f"transfer {entry.transfer} left"
            case BankSide.IN:
                return f"transfer {entry.transfer} came back"
    match entry.side:
        case BankSide.OUT:
            return f"conversion {entry.conversion}: what it sold left"
        case BankSide.IN:
            return f"conversion {entry.conversion}: what it bought came in"


def _bank(history: PayoutHistory) -> Html | None:
    if not history.instructions and not history.conversions:
        return None
    rows: list[Child] = []
    for entry in history.bank:
        rows.append(
            tr(
                {},
                td({}, _shown_text(entry)),
                td({"class": "num"}, _money(entry.amount_minor, entry.currency)),
                td({}, entry.bank_name),
                td({}, nato_date(entry.booked_on)),
            )
        )
    said: Child = p({"class": "muted"}, "Nothing yet.")
    if rows:
        said = _grid(("What", "Amount", "Bank account", "Booked"), rows)
    return section({}, h2({}, "What our bank showed"), said)


def render(shown: PayoutPage, note: str | None) -> Html:
    history = shown.history
    name = str(payout_public_id(history.facts.id))
    stuck: list[Child] = []
    for conversion in history.conversions:
        if conversion.state == ConversionState.NEEDS_PERSON:
            stuck.append(
                _stuck_conversion(payout_address(history.facts.id), conversion)
            )
    for each in history.instructions:
        if each.state == TransferState.NEEDS_PERSON:
            stuck.append(_stuck(payout_address(history.facts.id), each))
    return staff_page(
        name,
        MENU_PAGE,
        (),
        p({}, a({"href": MENU_PAGE}, "All payouts")),
        h1({}, f"Payout to {history.facts.merchant_name}"),
        p({"role": "status"}, strong({}, note)) if note else None,
        _facts(shown),
        _decide(shown),
        _gathering(history),
        stuck,
        section({}, h2({}, "What it pays"), _parts(history)),
        _conversions(history),
        _transfers(history),
        _look_again(history),
        _bank(history),
    )


# --- handlers ------------------------------------------------------------------------


async def _read(
    conn: Connection, payout_id: MerchantPayoutId, now: datetime
) -> PayoutPage | None:
    history = await payout_history(conn, payout_id)
    if history is None:
        return None
    facts = history.facts
    if history.decision is not None:
        shown_id = history.decision.destination_id or facts.destination_id
        destination = await read_destination(conn, shown_id)
        assert destination is not None, "a foreign key"
        return PayoutPage(
            history=history, destination=destination, blocker=None, misfit=None
        )
    seller = await read_merchant(conn, facts.merchant_id)
    destination = await destination_in_force(conn, facts.merchant_id)
    assert seller is not None, "a foreign key"
    assert destination is not None, "a merchant without one has no payouts"
    rail = await payout_rail(conn, facts.currency)
    balance = await merchant_balance(conn, facts.merchant_id, now)
    return PayoutPage(
        history=history,
        destination=destination,
        blocker=blocker_of(seller.kyb_state, rail),
        misfit=misfit_of(facts.currency, destination, balance),
    )


async def page(
    request: Request, database_url: str, open_connection: Connect, now: datetime
) -> Response:
    payout_id = parse_payout_id(request.path_params["payout_id"])
    if payout_id is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    async with await connect(database_url, open_connection=open_connection) as conn:
        shown = await _read(conn, payout_id, now)
    if shown is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    return HTMLResponse(render(shown, request.query_params.get("note")).markup)


def _back(payout_id: MerchantPayoutId, note: str) -> Response:
    return RedirectResponse(
        f"{payout_address(payout_id)}?{urlencode({'note': note})}", status_code=303
    )


async def _lock_its_payee(
    conn: Connection, payout_id: MerchantPayoutId
) -> LockedPayee | None:
    """Before the payout's own lock, as everywhere."""
    merchant_id = await payout_merchant(conn, payout_id)
    if merchant_id is None:
        return None
    return await lock_payee(conn, merchant_id)


def _withdrawn_note(withdrawn: Withdrawn) -> str:
    note = f"withdrawn: {_reason_text(withdrawn.reason)}"
    match withdrawn.reason:
        case WithdrawnReason.REFUSED:
            return note
        case WithdrawnReason.BALANCE_CHANGED | WithdrawnReason.CURRENCY_CHANGED:
            return f"{note}. The month is run again, and may make a new one"


async def post_approve(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    payout_id = parse_payout_id(request.path_params["payout_id"])
    if payout_id is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    sent = await read_form(request, ApproveForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        payee = await _lock_its_payee(conn, payout_id)
        if payee is None:
            return Response(NO_SUCH_PAYOUT, status_code=404)
        result = await approve(
            conn, payee, payout_id, int(sent.destination), PERSON, now, rng
        )
    match result:
        case Approved():
            note = "approved: it is sent once its money is there"
        case Withdrawn() as withdrawn:
            note = _withdrawn_note(withdrawn)
        case NotWaiting():
            note = "not approved: it was decided before"
        case DestinationChanged():
            note = "not approved: the account changed since, look at it first"
        case Blocked(blocker=blocker):
            note = f"not approved: {_blocker_text(blocker)}"
    return _back(payout_id, note)


async def post_refuse(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    payout_id = parse_payout_id(request.path_params["payout_id"])
    if payout_id is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        payee = await _lock_its_payee(conn, payout_id)
        if payee is None:
            return Response(NO_SUCH_PAYOUT, status_code=404)
        result = await refuse(conn, payee, payout_id, PERSON, now, rng)
    match result:
        case Withdrawn() as withdrawn:
            note = _withdrawn_note(withdrawn)
        case NotWaiting():
            note = "not refused: it was decided before"
    return _back(payout_id, note)


async def _transfer_named(
    conn: Connection, payout_id: MerchantPayoutId, transfer_id: PayoutInstructionId
) -> bool:
    history = await payout_history(conn, payout_id)
    if history is None:
        return False
    for each in history.instructions:
        if each.id == transfer_id:
            return True
    return False


def _stuck_note(result: Done | NotStuck, done: str) -> str:
    match result:
        case Done():
            return done
        case NotStuck():
            return "nothing done: it needs nobody any more"


async def post_look_again(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    payout_id = parse_payout_id(request.path_params["payout_id"])
    if payout_id is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    sent = await read_form(request, TransferForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if not await _transfer_named(conn, payout_id, sent.transfer):
            return Response("no such transfer", status_code=404)
        result = await look_again(conn, payout_id, sent.transfer, PERSON, now, rng)
    return _back(payout_id, _stuck_note(result, "the rail is asked for it once more"))


async def post_give_up(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    payout_id = parse_payout_id(request.path_params["payout_id"])
    if payout_id is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    sent = await read_form(request, TransferForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if not await _transfer_named(conn, payout_id, sent.transfer):
            return Response("no such transfer", status_code=404)
        result = await give_up(conn, payout_id, sent.transfer, PERSON, now, rng)
    return _back(payout_id, _stuck_note(result, "its money is in the balance again"))


async def post_look_for_money(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    payout_id = parse_payout_id(request.path_params["payout_id"])
    if payout_id is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if await payout_merchant(conn, payout_id) is None:
            return Response(NO_SUCH_PAYOUT, status_code=404)
        result = await look_for_money(conn, payout_id, PERSON, now, rng)
    return _back(
        payout_id, _stuck_note(result, "the rail is asked what the account holds")
    )


async def _conversion_named(
    conn: Connection, payout_id: MerchantPayoutId, conversion_id: PayoutConversionId
) -> bool:
    history = await payout_history(conn, payout_id)
    if history is None:
        return False
    for each in history.conversions:
        if each.id == conversion_id:
            return True
    return False


async def post_look_for_conversion(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    payout_id = parse_payout_id(request.path_params["payout_id"])
    if payout_id is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    sent = await read_form(request, ConversionForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if not await _conversion_named(conn, payout_id, sent.conversion):
            return Response("no such conversion", status_code=404)
        result = await look_for_conversion(
            conn, payout_id, sent.conversion, PERSON, now, rng
        )
    return _back(payout_id, _stuck_note(result, "the rail is asked for it once more"))


async def post_give_up_conversion(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    payout_id = parse_payout_id(request.path_params["payout_id"])
    if payout_id is None:
        return Response(NO_SUCH_PAYOUT, status_code=404)
    sent = await read_form(request, ConversionForm)
    if sent is None:
        return Response("bad form", status_code=400)
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        if not await _conversion_named(conn, payout_id, sent.conversion):
            return Response("no such conversion", status_code=404)
        result = await give_up_conversion(
            conn, payout_id, sent.conversion, PERSON, now, rng
        )
    return _back(payout_id, _stuck_note(result, "what is missing is bought anew"))
